"""
事件循环阻塞探针

通过周期性投递 sleep 协程测量主事件循环的实际调度延迟（loop lag），
用于发现同步阻塞操作（如 SQLite VACUUM、同步 Redis 长耗时调用）冻结
事件循环的故障场景。探针必须运行在主应用事件循环上（通过
core/task_manager.BackgroundTaskManager 在 lifespan 中注册）。
"""

import asyncio
import threading
import time
from collections import deque
from typing import Dict


class LoopLagMonitor:
    """事件循环阻塞监控器

    采样方式：每 interval 秒执行一次 await asyncio.sleep(interval)，
    实际耗时减去预期耗时即为该窗口内事件循环的调度延迟。
    """

    def __init__(self, window_seconds: float = 60.0):
        self._window_seconds = window_seconds
        self._samples = deque()  # (monotonic时间戳, 延迟秒)
        self._last_lag = 0.0
        self._running = False
        # snapshot 可能由后台监控线程调用，与主事件循环的采集并发，需加锁保护 deque
        self._lock = threading.Lock()

    async def run(self, interval: float = 1.0):
        """探针主循环，必须在主事件循环上运行"""
        self._running = True
        try:
            while True:
                start = time.monotonic()
                await asyncio.sleep(interval)
                lag = time.monotonic() - start - interval
                self._last_lag = lag
                now = time.monotonic()
                with self._lock:
                    self._samples.append((now, lag))
                    self._trim(now)
        finally:
            # 探针被取消或异常退出时复位运行标志，避免 snapshot 误报 running
            self._running = False

    def _trim(self, now: float):
        """清理窗口外的采样点"""
        cutoff = now - self._window_seconds
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def snapshot(self) -> Dict:
        """获取当前阻塞统计（跨线程读取安全，允许轻微滞后）

        Returns:
            dict: last=最近一次延迟(秒), max_60s/avg_60s=窗口内最大/平均延迟(秒)
        """
        now = time.monotonic()
        with self._lock:
            self._trim(now)
            samples = list(self._samples)
        max_lag = max((lag for _, lag in samples), default=0.0)
        avg_lag = sum(lag for _, lag in samples) / len(samples) if samples else 0.0
        return {
            "last": round(self._last_lag, 4),
            "max_60s": round(max_lag, 4),
            "avg_60s": round(avg_lag, 4),
            "sample_count": len(samples),
            "running": self._running,
        }


# 全局探针实例
loop_lag_monitor = LoopLagMonitor()
