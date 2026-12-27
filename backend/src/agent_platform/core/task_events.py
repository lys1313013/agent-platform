"""宠物任务事件的 Redis Pub/Sub 订阅端 broker。

`task_registry` 在任务生命周期事件（started/tool/finished）时发布到 Redis 频道
``agent-platform:pet_task_events``，这里维护 user_id → SSE 连接队列的内存注册表，由共享的
pubsub 订阅后台任务按 user_id 过滤后写入各队列。SSE 端点通过 ``stream()`` 消费：
连接即快照（读 task_registry），再收增量事件，附带心跳哨兵。

Redis 不可用时：发布侧静默丢弃（task_registry），订阅侧监听循环带退避重连，
SSE 降级为「连接即快照、无增量」。宠物是附属系统，不拖垮对话链路。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from uuid import UUID

import redis.asyncio as redis_async
import structlog

from agent_platform.core import task_registry
from agent_platform.core.config import settings
from agent_platform.core.task_registry import _EVENT_CHANNEL

logger = structlog.get_logger()

HEARTBEAT_SECONDS = 25.0
_RECONNECT_DELAY_SECONDS = 1.0
_QUEUE_MAX = 128


def _serialize(task: task_registry.RunningTask) -> dict:
    return {
        "session_id": task.session_id,
        "label": task.label,
        "tool": task.tool,
        "source": task.source,
        "chat_key": task.chat_key,
        "agent_id": task.agent_id,
        "workspace_id": task.workspace_id,
        "started_at": task.started_at,
    }


class TaskEventBroker:
    """进程内注册表 + 单条 Redis pubsub 订阅任务，向各 SSE 连接分发事件。"""

    def __init__(self) -> None:
        # user_id -> {queue: workspace_id filter or None}
        self._subscribers: dict[str, dict[asyncio.Queue, str | None]] = {}
        self._listen_task: asyncio.Task | None = None

    async def _ensure_running(self) -> None:
        if self._listen_task is not None and not self._listen_task.done():
            return
        self._listen_task = asyncio.create_task(self._listen_loop())

    async def shutdown(self) -> None:
        """Wait for the listener to release its Redis connection before exit."""
        task, self._listen_task = self._listen_task, None
        self._subscribers.clear()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _listen_loop(self) -> None:
        client = redis_async.Redis.from_url(settings.redis.url, decode_responses=True)
        try:
            while True:
                pubsub = client.pubsub()
                try:
                    await pubsub.subscribe(_EVENT_CHANNEL)
                    async for message in pubsub.listen():
                        if message["type"] != "message":
                            continue
                        self._dispatch(message["data"])
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("task_event_listen_failed", exc_info=True)
                finally:
                    # PubSub 会独占一条池连接；异常重连前必须显式归还，否则每次
                    # 断线都会遗留一条 in-use connection，最终耗尽默认的 100 条。
                    try:
                        await pubsub.aclose()
                    except Exception:
                        logger.warning("task_event_pubsub_close_failed", exc_info=True)
                await asyncio.sleep(_RECONNECT_DELAY_SECONDS)
        finally:
            await client.aclose()

    def _dispatch(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except ValueError:
            return
        user_id = str(data.get("user_id") or "")
        if not user_id:
            return
        workspace_id = str(data.get("workspace_id") or "")
        for q, workspace_filter in list(self._subscribers.get(user_id, {}).items()):
            if workspace_filter is not None and workspace_id != workspace_filter:
                continue
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                pass

    async def stream(
        self, user_id: UUID, workspace_id: str | UUID | None = None
    ) -> AsyncIterator[dict | None]:
        """先订阅再读快照，随后排空增量事件；超过心跳间隔未收到事件产出 None（心跳哨兵）。"""
        key = str(user_id)
        workspace_filter = str(workspace_id) if workspace_id else None
        queue: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_MAX)
        await self._ensure_running()
        self._subscribers.setdefault(key, {})[queue] = workspace_filter
        try:
            tasks = await task_registry.list_tasks(user_id, workspace_id=workspace_filter)
            yield {
                "type": "pet_task_snapshot",
                "tasks": [_serialize(t) for t in tasks],
            }
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
                except TimeoutError:
                    yield None
                    continue
                yield data
        finally:
            queues = self._subscribers.get(key)
            if queues is not None:
                queues.pop(queue, None)
                if not queues:
                    self._subscribers.pop(key, None)


broker = TaskEventBroker()
