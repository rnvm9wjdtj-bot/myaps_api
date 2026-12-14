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
                if _MUTEX_PATCH_INSTALLED:
                    # patch 已安装：acquire_connection 入口已自动持全局锁。这里若再
                    # 显式持有 _SQLITE_WRITE_LOCK 会导致同一协程二次 acquire（asyncio.Lock
                    # 不可重入）而死锁，故不再显式持锁。
                    await self._bulk_save(batch)
                else:
                    # patch 未安装（极少数导入失败场景）：回退到显式持锁，保留原有的
                    # 进程内写互斥保护，避免 database is locked 回归（此时 VACUUM 仍
                    # 显式持锁，两者通过同一把锁互斥）。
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

# ---------------------------------------------------------------------------
# Monkey-patch：给 SqliteClient.acquire_connection 包一层全局互斥锁
# ---------------------------------------------------------------------------
#
# 为什么需要：Tortoise SqliteClient 只有一个 self._lock（asyncio.Lock）串行化
# 自身 Connection 的使用。但 VACUUM 等绕过 ORM 的原生 sqlite3.connect 会创建
# 独立的 Connection，完全不受 self._lock 保护 —— 两个 Connection 竞争同一个
# 文件级锁 → database locked。
#
# 之前的方案是让 VACUUM 显式持有 _SQLITE_WRITE_LOCK，同时让 writer 的 flush
# 也持有它。但 storage.clean_old_data DELETE、FailedOperationRecovery save、
# logger DatabaseHandler bulk_create 这些 ORM 写入路径不走 _SQLITE_WRITE_LOCK，
# 只走 Tortoise 内部的 self._lock —— 两套独立锁完全不互斥。
#
# 本方案把 _SQLITE_WRITE_LOCK 包到 acquire_connection 入口，所有 ORM 调用
# 自动获取进程内互斥；VACUUM 继续显式持有 _SQLITE_WRITE_LOCK —— 这样整个
# 进程内对这个 SQLite 文件的所有读写（不管走 ORM 还是原生连接）最终都串行化。
# ---------------------------------------------------------------------------

_ORIGINAL_ACQUIRE_CONNECTION = None
# patch 是否已成功安装（供 BatchedSQLiteWriter 决定是否需要回退到显式持锁）
_MUTEX_PATCH_INSTALLED = False


class _MutexedConnectionWrapper:
    """ConnectionWrapper 外层再包一层全局进程内互斥锁。

    加锁顺序约束（关键，勿改）：必须先获取 inner（Tortoise 的 parent /
    transaction-wrapper 连接锁），再获取 _SQLITE_WRITE_LOCK（全局锁）。
    原因：SqliteTransactionContext.__aenter__ 会先持 parent 锁，事务内语句再经本
    包装器取锁；若这里反过来「先全局后 parent」，事务与普通操作并发时会出现
    parent↔global 反向加锁而死锁（已用脚本复现）。统一为 parent → global 即消除。
    """

    def __init__(self, inner_wrapper):
        self._inner = inner_wrapper

    async def __aenter__(self):
        # 1) 先取 Tortoise 连接锁（parent / transaction-wrapper），返回底层 connection
        conn = await self._inner.__aenter__()
        # 2) 再取全局进程内互斥锁
        try:
            await _SQLITE_WRITE_LOCK.acquire()
        except BaseException:
            # 必须捕获 BaseException：asyncio.CancelledError 是 BaseException 子类，
            # 用 except Exception 会漏捕，导致已持有的 inner 锁泄漏 → 整进程永久死锁。
            await self._inner.__aexit__(None, None, None)
            raise
        return conn

    async def __aexit__(self, *args):
        try:
            await self._inner.__aexit__(*args)
        finally:
            # finally 保证全局锁一定释放（全局锁泄漏后果最严重）
            _SQLITE_WRITE_LOCK.release()


def install_sqlite_mutex_patch() -> None:
    """在 lifespan startup 调用，patch SqliteClient.acquire_connection

    幂等 —— 重复调用不会覆盖原始方法。
    """
    global _ORIGINAL_ACQUIRE_CONNECTION, _MUTEX_PATCH_INSTALLED
    if _ORIGINAL_ACQUIRE_CONNECTION is not None:
        _MUTEX_PATCH_INSTALLED = True
        return
    try:
        from tortoise.backends.sqlite.client import SqliteClient
    except ImportError as e:
        logger.error(f"安装 SQLite 互斥锁 patch 失败：无法导入 SqliteClient: {e}")
        return

    _ORIGINAL_ACQUIRE_CONNECTION = SqliteClient.acquire_connection

    def _patched_acquire_connection(self):
        # original 返回 Tortoise 内部的 ConnectionWrapper（持 self._lock）
        # 我们再包一层 _MutexedConnectionWrapper（持 _SQLITE_WRITE_LOCK）
        inner = _ORIGINAL_ACQUIRE_CONNECTION(self)
        return _MutexedConnectionWrapper(inner)

    SqliteClient.acquire_connection = _patched_acquire_connection
    _MUTEX_PATCH_INSTALLED = True
    logger.info("SQLite 互斥锁 patch 已安装（所有 ORM 调用自动持全局锁）")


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
