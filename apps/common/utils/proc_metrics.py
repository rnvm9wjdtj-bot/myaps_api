"""
进程/文件系统附加指标采集（fd、磁盘 I/O 吞吐）。

供 apps.common.monitor.collectors.resource_collector 与
apps.common.utils.resource_monitor 共用，避免两处重复实现导致漂移。
"""

import os
import time
from typing import Any, Dict, Optional


def collect_fd_info(process) -> Optional[Dict[str, Any]]:
    """
    采集进程句柄/文件描述符指标（跨平台）。

    Unix/Linux: num_fds() + resource.getrlimit(RLIMIT_NOFILE)，返回 fd 数、软/硬限制与占用百分比。
    Windows:    num_handles()（GetProcessHandleCount）返回句柄总数；无每进程软上限，percent 置 None。
    任何异常均返回 None（静默降级，不影响其他指标采集）。
    """
    try:
        # Linux/Unix：文件描述符
        try:
            current = process.num_fds()
        except (AttributeError, NotImplementedError):
            current = None
        if current is None:
            # Windows：回退到句柄数（无每进程上限，percent 不适用）
            try:
                handles = process.num_handles()
            except (AttributeError, NotImplementedError):
                return None
            return {"current": handles, "soft": None, "hard": None, "percent": None, "kind": "handles"}
        result: Dict[str, Any] = {"current": current, "soft": None, "hard": None, "percent": None, "kind": "fd"}
        try:
            import resource as _res
            soft, hard = _res.getrlimit(_res.RLIMIT_NOFILE)
            result["soft"] = soft if soft != _res.RLIM_INFINITY else None
            result["hard"] = hard if hard != _res.RLIM_INFINITY else None
            if result["soft"] and result["soft"] > 0:
                result["percent"] = round(current / result["soft"] * 100, 2)
        except Exception:
            # 容器内拿不到 rlimit 的场景，percent 保持 None
            pass
        return result
    except Exception:
        return None


class DiskIOSampler:
    """磁盘 I/O 吞吐采样器（跨平台，Windows/Linux 均基于 psutil.disk_io_counters）。

    吞吐率需两次采样差值，故按实例维护上一次累计计数与时间戳；
    首次调用仅建立基线，返回 0 吞吐。各采集方各自持有实例，互不干扰。
    """

    def __init__(self) -> None:
        self._last = None  # (read_bytes, write_bytes, read_count, write_count, read_time, write_time, timestamp)

    def sample(self) -> Optional[Dict[str, Any]]:
        try:
            import psutil
            counters = psutil.disk_io_counters(perdisk=False)
            if counters is None:
                return None
            now = time.time()
            read_time = getattr(counters, "read_time", 0) or 0
            write_time = getattr(counters, "write_time", 0) or 0
            read_count = getattr(counters, "read_count", 0) or 0
            write_count = getattr(counters, "write_count", 0) or 0
            if self._last is None:
                self._last = (counters.read_bytes, counters.write_bytes, read_count, write_count,
                              read_time, write_time, now)
                return {"read_bps": 0.0, "write_bps": 0.0,
                        "read_bytes": counters.read_bytes, "write_bytes": counters.write_bytes,
                        "read_iops": 0.0, "write_iops": 0.0, "await_ms": 0.0,
                        "read_time_ms": read_time, "write_time_ms": write_time,
                        "util_percent": 0.0, "interval": 0.0}
            last_read, last_write, last_read_count, last_write_count, last_read_time, last_write_time, last_ts = self._last
            elapsed = now - last_ts
            if elapsed <= 0:
                elapsed = 0.001
            read_bps = max((counters.read_bytes - last_read) / elapsed, 0.0)
            write_bps = max((counters.write_bytes - last_write) / elapsed, 0.0)
            # IOPS：读写完成次数增量 / 采样间隔（跨平台，psutil read_count/write_count）
            delta_read_count = max(read_count - last_read_count, 0)
            delta_write_count = max(write_count - last_write_count, 0)
            read_iops = delta_read_count / elapsed
            write_iops = delta_write_count / elapsed
            # 平均 I/O 延迟 await(ms) = 读写耗时增量 / 操作数增量；无操作时为 0
            total_ops = delta_read_count + delta_write_count
            busy_ms = max(read_time - last_read_time, 0) + max(write_time - last_write_time, 0)
            await_ms = busy_ms / total_ops if total_ops > 0 else 0.0
            # 磁盘利用率（%util）：读写耗时增量 / 采样间隔，近似 iostat %util；并发/多队列可能 >100%，clamp 到 100
            elapsed_ms = elapsed * 1000.0
            util_percent = max(0.0, min(busy_ms / elapsed_ms * 100.0, 100.0)) if elapsed_ms > 0 else 0.0
            self._last = (counters.read_bytes, counters.write_bytes, read_count, write_count,
                          read_time, write_time, now)
            return {"read_bps": round(read_bps, 2), "write_bps": round(write_bps, 2),
                    "read_bytes": counters.read_bytes, "write_bytes": counters.write_bytes,
                    "read_iops": round(read_iops, 2), "write_iops": round(write_iops, 2),
                    "await_ms": round(await_ms, 2),
                    "read_time_ms": read_time, "write_time_ms": write_time,
                    "util_percent": round(util_percent, 2), "interval": round(elapsed, 3)}
        except Exception:
            return None
