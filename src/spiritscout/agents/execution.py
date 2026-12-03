"""执行所有权与协程生命周期；业务状态仍由任务黑板保存。"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from spiritscout.core.cleanup import finish_cleanup
from spiritscout.core.exceptions import SpiritScoutError
from spiritscout.core.ids import new_id


class TaskRuntime:
    def __init__(self, journal: Any = None):
        self.journal = journal
        self._jobs: dict[str, asyncio.Task] = {}
        self._cancelling: set[str] = set()
        self._observed: set[str] = set()
        self._closed = False
        self._tasks: dict[str, Any] = {}

    def launch(self, task: Any, runner: Callable[[], Awaitable[Any]]) -> asyncio.Task:
        if self._closed or task.task_id in self._jobs:
            raise SpiritScoutError(f'任务已被领取或运行时已关闭：{task.task_id}')
        attempt = new_id('attempt')

        async def execute():
            if self.journal is not None:
                from spiritscout.core.models import BlackboardLayer

                row = self.journal.blackboard.read_versioned(BlackboardLayer.TASK_STATE, task.task_id)
                revision = row[1] if row else 0
                if not self.journal.claim_task(task.task_id, attempt, revision):
                    raise SpiritScoutError(f'任务已有执行归属，不能自动重放：{task.task_id}')
            try:
                return await runner()
            finally:
                if self.journal is not None:
                    self.journal.settle_task(task.task_id, attempt, f'task_state:{task.task_id}')

        job = asyncio.create_task(execute(), name=f'executor-{task.task_id}')
        self._jobs[task.task_id] = job
        self._tasks[task.task_id] = task
        return job

    async def join(self, task_id: str) -> Any:
        # 取消等待者不等于结束实际任务；取消须走 cancel 并等待回收。
        job = self._jobs[task_id]
        try:
            return await asyncio.shield(job)
        finally:
            if job.done():
                self._observed.add(task_id)

    async def cancel(self, task_id: str, reason: str = '') -> None:
        job = self._jobs.get(task_id)
        if job is None:
            return
        if not job.done() and task_id not in self._cancelling:
            self._cancelling.add(task_id)
            job.cancel(reason)
        async def settle_cancel():
            result = (await asyncio.gather(job, return_exceptions=True))[0]
            task = self._tasks[task_id]
            from spiritscout.core.models import BlackboardLayer, TaskStatus

            if job.cancelled() and task.status == TaskStatus.PENDING:
                task.status = TaskStatus.CANCELLED
                if self.journal is not None:
                    bb = self.journal.blackboard
                    data = bb.read(BlackboardLayer.TASK_STATE, task_id)
                    if data is not None:
                        data['task'] = task.model_dump(mode='json')
                        for route in data.get('routes', []):
                            if route.get('status') in {'pending', 'running', 'dispatched'}:
                                route['status'] = TaskStatus.CANCELLED.value
                        bb.write(BlackboardLayer.TASK_STATE, task_id, data, updated_by='task-runtime')
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError) and task_id not in self._observed:
                self._observed.add(task_id)
                raise result

        await finish_cleanup(settle_cancel())

    async def close(self) -> None:
        self._closed = True
        results = await finish_cleanup(asyncio.gather(*(self.cancel(task_id, '运行时关闭')
                                                       for task_id in self._jobs), return_exceptions=True))
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                raise result

    async def run(self, task: Any, runner: Callable[[], Awaitable[Any]]) -> Any:
        self.launch(task, runner)
        try:
            return await self.join(task.task_id)
        except asyncio.CancelledError:
            await finish_cleanup(self.cancel(task.task_id, '父任务取消'))
            raise
