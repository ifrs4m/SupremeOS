import asyncio
import logging
import uuid
from typing import Dict, Optional

logger = logging.getLogger("supreme.tasks")


class TaskManager:
    """Per-user task registry. One task per (chat_id, feature) — starting a new one
    cancels the old one, so infinite loops can never duplicate after reconnect."""

    def __init__(self):
        self._tasks: Dict[tuple, asyncio.Task] = {}

    def _key(self, chat_id, feature):
        return (chat_id, feature)

    def start(self, coro, chat_id=None, feature="misc", name=None) -> asyncio.Task:
        key = self._key(chat_id, feature)
        old = self._tasks.pop(key, None)
        if old and not old.done():
            old.cancel()
        task = asyncio.create_task(coro, name=name or f"task:{chat_id}:{feature}")
        self._tasks[key] = task
        task.add_done_callback(lambda t, k=key: self._tasks.pop(k, None) if self._tasks.get(k) is t else None)
        return task

    def is_running(self, chat_id, feature) -> bool:
        task = self._tasks.get(self._key(chat_id, feature))
        return bool(task and not task.done())

    def cancel(self, chat_id=None, feature=None):
        """Cancel tasks by chat and/or feature. None matches everything."""
        to_cancel = []
        for key, task in list(self._tasks.items()):
            k_chat, k_feat = key
            if (chat_id is None or k_chat == chat_id) and (feature is None or k_feat == feature):
                to_cancel.append(key)
        for key in to_cancel:
            task = self._tasks.pop(key, None)
            if task and not task.done():
                task.cancel()

    def cancel_all(self):
        for key, task in list(self._tasks.items()):
            if task and not task.done():
                task.cancel()
        self._tasks.clear()

    def active_keys(self) -> list:
        return [k for k, t in self._tasks.items() if not t.done()]

    def count(self) -> int:
        return sum(1 for t in self._tasks.values() if not t.done())


async def cancel_and_wait(task: Optional[asyncio.Task]):
    if not task:
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


def new_id() -> str:
    return uuid.uuid4().hex[:8]
