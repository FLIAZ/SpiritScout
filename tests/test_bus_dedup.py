"""总线事件幂等去重：重复事件不重复执行，去重窗口有界不随会话增长。"""

from __future__ import annotations

import asyncio
import unittest

from spiritscout.bus.base import SEEN_EVENT_WINDOW, Subscription, remember_event
from spiritscout.bus.inprocess import InProcessBus
from spiritscout.core.models import Event


async def _noop(event: Event) -> None:
    return None


class SeenWindowTests(unittest.TestCase):
    def test_duplicate_event_is_rejected_once(self) -> None:
        sub = Subscription(pattern="bb.*", handler=_noop)
        self.assertTrue(remember_event(sub, "e1"))
        self.assertFalse(remember_event(sub, "e1"))

    def test_window_evicts_oldest_and_stays_bounded(self) -> None:
        sub = Subscription(pattern="bb.*", handler=_noop)
        for i in range(SEEN_EVENT_WINDOW + 10):
            remember_event(sub, f"e{i}")
        self.assertEqual(len(sub.seen_event_ids), SEEN_EVENT_WINDOW)
        self.assertNotIn("e0", sub.seen_event_ids)          # 最旧已淘汰
        self.assertIn(f"e{SEEN_EVENT_WINDOW + 9}", sub.seen_event_ids)
        # 窗口语义：防近期重放，不承诺永久记忆——淘汰后旧 id 不再拦截
        self.assertTrue(remember_event(sub, "e0"))


class InProcessDedupDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_event_delivers_once(self) -> None:
        bus = InProcessBus()
        await bus.start()
        self.addAsyncCleanup(bus.stop)
        seen: list[str] = []

        async def handler(event: Event) -> None:
            seen.append(event.event_id)

        bus.subscribe("bb.*", handler)
        event = Event(topic="bb.vuln", event_id="evt-1")
        await bus.publish(event)
        await bus.publish(event)
        await asyncio.sleep(0.3)   # 等派发循环消化队列
        self.assertEqual(seen, ["evt-1"])


if __name__ == "__main__":
    unittest.main()


class FailedDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_subscriber_can_retry_without_repeating_successful_peer(self):
        bus = InProcessBus(rate_limit_per_second=0)
        await bus.start()
        self.addAsyncCleanup(bus.stop)
        attempts, peer = [], []

        async def flaky(event):
            attempts.append(event.event_id)
            if len(attempts) == 1:
                raise RuntimeError('first delivery failed')

        async def healthy(event):
            peer.append(event.event_id)

        sub = bus.subscribe('task.*', flaky)
        bus.subscribe('task.*', healthy)
        event = Event(topic='task.dispatch', event_id='retryable')
        await bus.publish(event)
        await asyncio.wait_for(bus._queue.join(), 1)
        self.assertNotIn(event.event_id, sub.seen_event_ids)
        self.assertEqual(bus.stats()['failed_deliveries'][0]['event_id'], event.event_id)
        self.assertEqual(await bus.retry_failed(), 1)
        await asyncio.wait_for(bus._queue.join(), 1)
        self.assertEqual(attempts, ['retryable', 'retryable'])
        self.assertEqual(peer, ['retryable'])
        self.assertEqual(bus.stats()['handler_errors'], 1)
        self.assertEqual(bus.stats()['failed_deliveries'], [])

    async def test_failed_payload_buffer_is_bounded_and_exposes_overflow_reference(self):
        from spiritscout.bus.inprocess import MAX_RETRY_PAYLOAD_BYTES

        bus = InProcessBus(rate_limit_per_second=0)
        await bus.start()
        self.addAsyncCleanup(bus.stop)

        async def fail(event):
            raise RuntimeError('failed')

        bus.subscribe('task.*', fail)
        await bus.publish(Event(topic='task.dispatch', event_id='large-failure',
                                payload={'text': 'x' * (MAX_RETRY_PAYLOAD_BYTES + 1)}))
        await asyncio.wait_for(bus._queue.join(), 2)
        stats = bus.stats()
        self.assertEqual(stats['retry_payload_bytes'], 0)
        self.assertEqual(stats['retry_evicted'], 1)
        self.assertEqual(stats['last_failure']['event_id'], 'large-failure')
        self.assertEqual(await bus.retry_failed(), 0)
