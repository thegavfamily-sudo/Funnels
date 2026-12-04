# ============================================================================
# shard_pool.py — шардированный пул потоков
#
# Зачем: раньше бот обрабатывал апдейты ПОСЛЕДОВАТЕЛЬНО — один медленный
# пользователь (задержка шага, анимация кубика, сеть) тормозил всех остальных.
#
# Пул шардует работу по ключу: одинаковый ключ (пользователь) ВСЕГДА
# попадает в один поток — порядок сообщений и отсутствие гонок на строке
# пользователя сохраняются; разные ключи обрабатываются параллельно.
#
# Задачи — замыкания без аргументов (submit(key, fn)).
# ============================================================================

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)


class ShardPool:
    """Пул из size потоков; ключ → шард через hash(str(key)) % size."""

    def __init__(self, name: str, size: int):
        self.name = name
        self._size = max(1, int(size))
        self._queues: list[queue.Queue] = \
            [queue.Queue() for _ in range(self._size)]
        self._threads = [
            threading.Thread(target=self._loop, args=(q,),
                             name=f'{name}-{index}', daemon=True)
            for index, q in enumerate(self._queues)
        ]
        for thread in self._threads:
            thread.start()

    def submit(self, key: Any, fn: Callable[[], None]) -> None:
        """Поставить работу в шард ключа (не блокирует)."""
        index = hash(str(key)) % self._size
        self._queues[index].put(fn)

    def _loop(self, q: queue.Queue) -> None:
        while True:
            fn = q.get()
            if fn is None:
                return
            try:
                fn()
            except Exception as error:  # noqa: BLE001
                logger.error('[%s] задача упала: %s', self.name, error)

    def stop(self, timeout: float = 10.0) -> None:
        """Дождаться оставшихся задач (сентинелы — после очередей) и выйти.

        Общий дедлайн на все потоки, чтобы останов не завис на спящих
        задачах (time.sleep в шагах).
        """
        for q in self._queues:
            q.put(None)
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
