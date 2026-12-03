"""单进程异步总线（默认后端）。

语义与分布式后端一致：主题分区 Pub/Sub、事件优先级派发、令牌桶流量控制、
消费方幂等去重。单进程 MVP 阶段确定性最强；分布式部署时切换 redis/nats。
"""

from __future__ import annotations

import asyncio
import itertools
import time
import uuid
from collections import OrderedDict

from spiritscout.bus.base import (
    SEEN_EVENT_WINDOW,
    EventBus,
    EventHandler,
    Subscription,
    remember_event,
)
from spiritscout.core.models import Event

MAX_RETRY_PAYLOAD_BYTES = 8 * 1024 * 1024


class InProcessBus(EventBus):
    def __init__(self, queue_maxsize: int = 10000, rate_limit_per_second: float = 1000.0):
        self._queue: asyncio.PriorityQueue[tuple[int, float, int, Event]] = asyncio.PriorityQueue(
            maxsize=queue_maxsize
        )
        self._subs: dict[str, Subscription] = {}
        self._dispatcher: asyncio.Task | None = None
        self._running = False
        self._rate_limit = rate_limit_per_second
        self._tokens = rate_limit_per_second
        self._last_refill = time.monotonic()
        self._published = 0
        self._delivered = 0
        self._dropped = 0
        self._handler_errors = 0
        self._failed: OrderedDict[tuple[str, str], tuple[Event, str, int]] = OrderedDict()
        self._retry_evicted = 0
        self._failed_bytes = 0
        self._last_failure: dict = {}
        self._inflight: tuple[str, str] | None = None
        self._sequence = itertools.count()

    # ------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._dispatcher = asyncio.create_task(self._dispatch_loop(), name="bus-dispatcher")

    async def stop(self) -> None:
        self._running = False
        if self._dispatcher:
            self._dispatcher.cancel()
            try:
                await self._dispatcher
            except asyncio.CancelledError:
                pass
            self._dispatcher = None

    # ------------------------------------------------------------ 发布/订阅

    async def publish(self, event: Event) -> None:
        if not self._running:
            raise RuntimeError("进程内总线未启动")
        if not event.event_id:
            event.event_id = f"evt-{uuid.uuid4().hex[:12]}"
        await self._throttle()
        # 优先级队列：(priority 小者优先, 时间戳)
        item = (event.priority, event.ts.timestamp(), next(self._sequence), event)
        # 满队列施加背压，不能假报成功使 outbox 丢失补送机会。
        await self._queue.put(item)
        self._published += 1

    def subscribe(self, pattern: str, handler: EventHandler, sub_id: str = "") -> Subscription:
        sub_id = sub_id or f"sub-{uuid.uuid4().hex[:8]}"
        sub = Subscription(pattern=pattern, handler=handler, sub_id=sub_id)
        self._subs[sub_id] = sub
        return sub

    def unsubscribe(self, sub_id: str) -> None:
        self._subs.pop(sub_id, None)

    def stats(self) -> dict:
        return {
            "backend": "inprocess",
            "published": self._published,
            "delivered": self._delivered,
            "dropped": self._dropped,
            "handler_errors": self._handler_errors,
            "failed_deliveries": [{"subscriber": sub_id, "event_id": identifier, "topic": event.topic,
                                   "error_type": error} for (sub_id, identifier), (event, error, _) in self._failed.items()],
            "retry_evicted": self._retry_evicted,
            "retry_payload_bytes": self._failed_bytes,
            "last_failure": self._last_failure,
            "inflight": self._inflight,
            "queue_size": self._queue.qsize(),
            "subscriptions": len(self._subs),
        }

    async def retry_failed(self) -> int:
        """显式重送通知；不代表允许重放其触发的工具副作用。"""
        events = {event.event_id: event for event, _, _ in self._failed.values()}
        for event in events.values():
            await self.publish(event)
        return len(events)

    def _remember_failure(self, sub: Subscription, event: Event, error_type: str) -> None:
        encoded = event.model_dump_json()
        size = len(encoded.encode())
        key = (sub.sub_id, event.event_id)
        previous = self._failed.pop(key, None)
        if previous is not None:
            self._failed_bytes -= previous[2]
        self._last_failure = {'subscriber': sub.sub_id, 'event_id': event.event_id,
                              'topic': event.topic, 'error_type': error_type}
        # 故障缓冲不能被大工具输出撑爆；关键工作始终从持久化任务恢复。
        if size > MAX_RETRY_PAYLOAD_BYTES:
            self._retry_evicted += 1
            return
        self._failed[key] = (Event.model_validate_json(encoded), error_type, size)
        self._failed_bytes += size
        while len(self._failed) > SEEN_EVENT_WINDOW or self._failed_bytes > MAX_RETRY_PAYLOAD_BYTES:
            _, (_, _, removed) = self._failed.popitem(last=False)
            self._failed_bytes -= removed
            self._retry_evicted += 1

    # ------------------------------------------------------------ 内部

    async def _throttle(self) -> None:
        """令牌桶流量控制。"""
        if self._rate_limit <= 0:
            return
        while True:
            now = time.monotonic()
            elapsed = now - self._last_refill
            self._tokens = min(self._rate_limit, self._tokens + elapsed * self._rate_limit)
            self._last_refill = now
            if self._tokens >= 1:
                self._tokens -= 1
                return
            await asyncio.sleep((1 - self._tokens) / self._rate_limit)

    async def _dispatch_loop(self) -> None:
        while self._running:
            try:
                _, _, _, event = await asyncio.wait_for(self._queue.get(), timeout=0.2)
            except TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            try:
                for sub in list(self._subs.values()):
                    if not sub.matches(event.topic) or event.event_id in sub.seen_event_ids:
                        continue
                    try:
                        self._inflight = (sub.sub_id, event.event_id)
                        await sub.handler(event)
                        remember_event(sub, event.event_id)
                        prior = self._failed.pop((sub.sub_id, event.event_id), None)
                        if prior is not None:
                            self._failed_bytes -= prior[2]
                        self._delivered += 1
                    except asyncio.CancelledError:
                        self._remember_failure(sub, event, 'CancelledError')
                        raise
                    except Exception as exc:  # noqa: BLE001 —— 失败不确认消费，也不自动重放副作用
                        self._handler_errors += 1
                        self._remember_failure(sub, event, type(exc).__name__)
                    finally:
                        self._inflight = None
            finally:
                self._queue.task_done()
