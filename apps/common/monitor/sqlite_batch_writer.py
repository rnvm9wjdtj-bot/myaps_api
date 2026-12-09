"""
SQLite 批量队列写入器

解决 SQLite "database is locked" 的核心方案：
- 生产者只做 queue.put_nowait()，零阻塞、零并发任务
- 单消费者协程串行 bulk_create，保证同一时刻只有一个 SQLite 写入
- 阈值触发（batch_size）+ 定时触发（flush_interval）双保险
- 失败自动重试（指数退避），重试耗尽后打 error 日志并丢弃
- lifespan 关闭时 graceful drain

同一 SQLite 文件的不同表共享一个全局写入锁，彻底消除写-写竞争。
"""

import asyncio
from typing import Callable, List, Any, Optional, Dict
from globalobjects import logger as log_config

logger = log_config.get_logger(__name__)


# ---------------------------------------------------------------------------
# 全局 SQLite 写入锁 —— 所有 BatchedSQLiteWriter 共享
# 保证同一 SQLite 文件在整个进程内同时只有一个 ORM 写操作
# ---------------------------------------------------------------------------
_SQLITE_WRITE_LOCK = asyncio.Lock()


class BatchedSQLiteWriter:
    """
    通用 SQLite 批量队列写入器

    Usage:
        writer = BatchedSQLiteWriter(
            name="api_requests",
            bulk_save_fn=APIRequest.bulk_create,
            batch_size=100,
            flush_interval=1.0,
        )
        await writer.start()

        # 任何位置、任何协程（包括线程 → 通过 call_soon_threadsafe）
        writer.enqueue({"method": "GET", "path": "/api/foo", ...})
    """

    def __init__(
        self,
        name: str,
        bulk_save_fn: Callable[[List[Dict[str, Any]]], Any],
        batch_size: int = 100,
        flush_interval: float = 1.0,
        max_retries: int = 5,
        initial_backoff: float = 0.1,
        queue_size: int = 20000,
    ):
        self.name = name
        self._bulk_save = bulk_save_fn
        self._batch_size = batch_size
        self._flush_interval = flush_interval
        self._max_retries = max_retries
        self._initial_backoff = initial_backoff
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=queue_size)
        self._consumer_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._dropped = 0
        self._written_total = 0

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def start(self):
        if self._consumer_task is not None:
            return
        self._stopping = False
        self._consumer_task = asyncio.create_task(self._consumer_loop())
        logger.info(f"SQLite 批量写入器 [{self.name}] 已启动 (batch={self._batch_size}, interval={self._flush_interval}s)")

    async def stop_and_drain(self, timeout: float = 15.0) -> int:
        self._stopping = True
        try:
            self._queue.put_nowait(None)  # 哨兵
        except asyncio.QueueFull:
            pass

        if self._consumer_task is not None:
            try:
                await asyncio.wait_for(self._consumer_task, timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning(f"SQLite 批量写入器 [{self.name}] drain 超时，强制取消")
                self._consumer_task.cancel()
                try:
                    await self._consumer_task
                except (asyncio.CancelledError, Exception):
                    pass
            finally:
                self._consumer_task = None

        remaining = self._queue.qsize()
        if remaining > 0:
            logger.error(f"SQLite 批量写入器 [{self.name}] 关闭后仍有 {remaining} 条滞留在队列中（已丢弃）")
            self._dropped += remaining

        logger.info(
            f"SQLite 批量写入器 [{self.name}] 已停止 — "
            f"累计写入 {self._written_total} 条，丢弃 {self._dropped} 条"
        )
        return self._written_total

    # ------------------------------------------------------------------ #
    # 生产者接口（非阻塞，可跨线程调用）
    # ------------------------------------------------------------------ #
    def enqueue(self, item: Dict[str, Any]) -> bool:
        if self._stopping:
            self._dropped += 1
            return False
        try:
            self._queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            self._dropped += 1
            if self._dropped % 100 == 1 or self._dropped <= 5:
                logger.error(
                    f"SQLite 批量写入器 [{self.name}] 队列已满，丢弃监控记录（累计丢弃 {self._dropped} 条）"
                )
            return False

    # ------------------------------------------------------------------ #
    # 消费者循环（单协程串行写入）
    # ------------------------------------------------------------------ #
    async def _consumer_loop(self):
        while True:
            batch = await self._collect_batch()
            if batch is None:
                while not self._queue.empty():
                    tail = await self._drain_available()
                    if tail:
                        await self._write_with_retry(tail)
                return

            if batch:
                await self._write_with_retry(batch)

    async def _collect_batch(self) -> Optional[List[Dict[str, Any]]]:
        first: Optional[Dict[str, Any]] = None
        try:
            first = await asyncio.wait_for(self._queue.get(), timeout=self._flush_interval)
        except asyncio.TimeoutError:
            if self._queue.empty():
                return []
            try:
                first = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return []

        if first is None:
            return None

        batch = [first]
        while len(batch) < self._batch_size:
            try:
                item = self._queue.get_nowait()
                if item is None:
                    self._stopping = True
                    break
                batch.append(item)
            except asyncio.QueueEmpty:
                break

        return batch

    async def _drain_available(self) -> List[Dict[str, Any]]:
        result = []
        while not self._queue.empty():
            try:
                item = self._queue.get_nowait()
                if item is None:
                    self._stopping = True
                    break
                result.append(item)
            except asyncio.QueueEmpty:
                break
        return result

    async def _write_with_retry(self, batch: List[Dict[str, Any]]):
        if not batch:
            return

        retries = 0
        backoff = self._initial_backoff

        while True:
            try:
                async with _SQLITE_WRITE_LOCK:
                    await self._bulk_save(batch)

                self._written_total += len(batch)
                return
            except Exception as e:
                retries += 1
                if retries > self._max_retries:
                    self._dropped += len(batch)
                    logger.error(
                        f"SQLite 批量写入器 [{self.name}] 写入失败，"
                        f"重试 {self._max_retries} 次耗尽，丢弃 {len(batch)} 条: {e}"
                    )
                    return

                msg = str(e).lower()
                hint = ""
                if "locked" in msg or "operationalerror" in msg:
                    hint = "（SQLite 锁冲突，正在重试）"

                logger.warning(
                    f"SQLite 批量写入器 [{self.name}] 第 {retries}/{self._max_retries} 次重试 — "
                    f"{backoff:.2f}s 后重试 {len(batch)} 条 {hint}: {e}"
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 8.0)


# ---------------------------------------------------------------------------
# 两个预构建的全局写入器单例
# ---------------------------------------------------------------------------

async def _bulk_save_api_requests(items: List[Dict[str, Any]]) -> int:
    """写入 APIRequest 表（HTTP 入站请求），按 request_id 去重（已存在则跳过）"""
    if not items:
        return 0
    from .models import APIRequest
    try:
        # 批内去重：同批次重复 request_id 只保留第一条（request_id 为 None 不参与去重）
        seen_ids = set()
        deduped = []
        for d in items:
            rid = d.get("request_id")
            if rid is None:
                deduped.append(d)
            elif rid not in seen_ids:
                seen_ids.add(rid)
                deduped.append(d)

        # 查库去重：过滤数据库中已存在的 request_id（防御重复收集）
        to_save = deduped
        batch_ids = [d["request_id"] for d in deduped if d.get("request_id") is not None]
        if batch_ids:
            existing = await APIRequest.filter(request_id__in=batch_ids).values_list("request_id", flat=True)
            existing_set = set(existing)
            if existing_set:
                to_save = [d for d in deduped if d.get("request_id") not in existing_set]

        if to_save:
            # Tortoise bulk_create 返回 None（只执行 INSERT 不返回实例）
            # 所以我们返回 len(items) 作为写入条数
            await APIRequest.bulk_create([APIRequest(**d) for d in to_save])
        return len(to_save)
    except Exception as e:
        logger.error(f"_bulk_save_api_requests 失败: {e}")
        raise


async def _bulk_save_outbound_requests(items: List[Dict[str, Any]]) -> int:
    """写入 OutboundAPIRequest 表（对外 HTTP 请求）"""
    if not items:
        return 0
    from .models import OutboundAPIRequest
    try:
        await OutboundAPIRequest.bulk_create([OutboundAPIRequest(**d) for d in items])
        return len(items)
    except Exception as e:
        logger.error(f"_bulk_save_outbound_requests 失败: {e}")
        raise


api_request_writer = BatchedSQLiteWriter(
    name="api_requests",
    bulk_save_fn=_bulk_save_api_requests,
    batch_size=200,
    flush_interval=1.0,
    max_retries=8,
    initial_backoff=0.1,
    queue_size=30000,
)

outbound_request_writer = BatchedSQLiteWriter(
    name="outbound_api_requests",
    bulk_save_fn=_bulk_save_outbound_requests,
    batch_size=100,
    flush_interval=1.0,
    max_retries=8,
    initial_backoff=0.1,
    queue_size=30000,
)


async def start_all_writers():
    """lifespan startup 阶段调用"""
    await api_request_writer.start()
    await outbound_request_writer.start()


async def stop_all_writers() -> None:
    """lifespan shutdown 阶段调用"""
    await api_request_writer.stop_and_drain(timeout=15.0)
    await outbound_request_writer.stop_and_drain(timeout=15.0)
