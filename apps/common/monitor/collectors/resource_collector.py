"""
资源指标采集器

采集 CPU、内存、线程等系统资源指标
"""

import time
import platform
import psutil
from typing import Dict, Any, Optional
from globalobjects import logger as log_config
from apps.common.utils.proc_metrics import (
    collect_fd_info as _collect_fd_info,
    collect_inode_info as _collect_inode_info,
)

logger = log_config.get_logger(__name__)


def _get_threads_threshold() -> int:
    """线程数告警阈值（与 check_thresholds 默认口径一致，供前端进度条折算占用）"""
    try:
        from core.settings import MONITOR_THRESHOLDS
        return MONITOR_THRESHOLDS.get('resource', {}).get('threads', 200)
    except Exception:
        return 200


def _get_loop_lag_snapshot():
    """获取事件循环阻塞快照，探针未运行时返回None"""
    try:
        from apps.common.monitor.loop_lag import loop_lag_monitor
        snap = loop_lag_monitor.snapshot()
        return snap if snap.get("running") else None
    except Exception:
        return None



class ResourceCollector:
    """资源指标采集器"""
    
    # 类级别的静态变量，用于网络带宽计算（跨实例共享）
    _class_last_network_stats = None
    _class_last_network_total = None
    _class_last_network_timestamp = None

    # "变化"副指标的时间窗长度（秒）
    _THREADS_DELTA_INTERVAL = 5

    def __init__(self):
        self._process = psutil.Process()
        self._cpu_count = psutil.cpu_count()
        # 实例级别变量（CPU/内存等）
        self._last_network_stats = None
        self._last_network_total = None
        self._last_network_timestamp = None
        # 线程峰值与窗口基线（用于"峰值 / 变化"副指标）
        self._threads_peak = 0
        self._threads_window_base = None
        self._threads_window_start = 0.0

    def _track_threads(self, threads: int) -> tuple:
        """更新线程峰值与相对窗口基线的变化，返回 (peak, delta)。

        delta 采用固定时间窗基线：同一窗口内无论哪个采集源调用
        （overview 轮询 / health 检查），都得到相对同一基线的差值，
        避免多采集源交替更新上次值导致 delta 恒为 0。
        """
        if threads > self._threads_peak:
            self._threads_peak = threads
        now = time.time()
        if now - self._threads_window_start >= self._THREADS_DELTA_INTERVAL:
            self._threads_window_start = now
            self._threads_window_base = threads
        delta = 0 if self._threads_window_base is None else threads - self._threads_window_base
        return self._threads_peak, delta

    def get_current_metrics(self) -> Dict[str, Any]:
        """
        获取当前资源使用指标

        Returns:
            Dict: 包含 CPU、内存、线程等指标的字典
        """
        try:
            memory = self._process.memory_info()
            # 减少阻塞时间，提高响应速度
            system_cpu = psutil.cpu_percent(interval=0.01)
            process_cpu = self._process.cpu_percent(interval=0.0)
            threads = self._process.num_threads()
            threads_peak, threads_delta = self._track_threads(threads)
            # 系统内存口径，与 resource_monitor._monitor_loop 告警口径一致
            vm = psutil.virtual_memory()
            from core.settings import BASE_DIR
            # 磁盘/负载/swap 系统级指标（磁盘统计应用根目录所在文件系统，兼容独立挂载点/容器）
            disk = psutil.disk_usage(str(BASE_DIR))
            load1, load5, load15 = psutil.getloadavg()
            swap = psutil.swap_memory()
            fd_info = _collect_fd_info(self._process)
            inode_info = _collect_inode_info(str(BASE_DIR))

            return {
                "timestamp": time.time(),
                "memory": {
                    "rss": round(memory.rss / 1024 / 1024, 2),  # 进程RSS（MB），供进程维度参考
                    "vms": round(memory.vms / 1024 / 1024, 2),
                    "percent": round(vm.used / vm.total * 100, 2) if vm.total else 0,  # 系统内存使用率（%）
                    "used": round(vm.used / 1024 / 1024, 2),  # 系统已用内存（MB）
                    "total": round(vm.total / 1024 / 1024, 2),  # 系统总内存（MB）
                },
                "disk": {
                    "percent": round(disk.percent, 2),  # 磁盘空间使用率（%）
                    "used": round(disk.used / 1024 / 1024 / 1024, 2),  # 已用（GB）
                    "total": round(disk.total / 1024 / 1024 / 1024, 2),  # 总量（GB）
                    "free": round(disk.free / 1024 / 1024 / 1024, 2),  # 剩余（GB）
                },
                "load": {
                    "load1": round(load1, 2),
                    "load5": round(load5, 2),
                    "load15": round(load15, 2),
                },
                "swap": {
                    "percent": round(swap.percent, 2),  # Swap使用率（%）
                    "used": round(swap.used / 1024 / 1024, 2),  # 已用（MB）
                    "total": round(swap.total / 1024 / 1024, 2),  # 总量（MB）
                },
                "loop_lag": _get_loop_lag_snapshot(),
                "cpu": {
                    "system": round(system_cpu, 2),
                    "process": round(process_cpu, 2),
                    "process_system_percent": round(process_cpu / self._cpu_count, 2) if self._cpu_count else 0,
                    "count": self._cpu_count,
                },
                "threads": threads,
                "threads_peak": threads_peak,
                "threads_delta": threads_delta,
                "threads_threshold": _get_threads_threshold(),
                "uptime": round(time.time() - self._process.create_time(), 2),
                "fd": fd_info,
                "inode": inode_info,
            }
        except Exception as e:
            logger.error(f"采集资源指标失败: {e}")
            return {
                "timestamp": time.time(),
                "error": str(e),
            }

    async def get_current_metrics_async(self) -> Dict[str, Any]:
        """
        异步获取当前资源使用指标

        Returns:
            Dict: 包含 CPU、内存、线程等指标的字典
        """
        try:
            memory = self._process.memory_info()
            # 减少阻塞时间，提高响应速度
            system_cpu = psutil.cpu_percent(interval=0.01)
            process_cpu = self._process.cpu_percent(interval=0.0)
            threads = self._process.num_threads()
            threads_peak, threads_delta = self._track_threads(threads)
            # 系统内存口径，与 resource_monitor._monitor_loop 告警口径一致
            vm = psutil.virtual_memory()
            from core.settings import BASE_DIR
            # 磁盘/负载/swap 系统级指标（磁盘统计应用根目录所在文件系统，兼容独立挂载点/容器）
            disk = psutil.disk_usage(str(BASE_DIR))
            load1, load5, load15 = psutil.getloadavg()
            swap = psutil.swap_memory()
            fd_info = _collect_fd_info(self._process)
            inode_info = _collect_inode_info(str(BASE_DIR))

            return {
                "timestamp": time.time(),
                "memory": {
                    "rss": round(memory.rss / 1024 / 1024, 2),  # 进程RSS（MB），供进程维度参考
                    "vms": round(memory.vms / 1024 / 1024, 2),
                    "percent": round(vm.used / vm.total * 100, 2) if vm.total else 0,  # 系统内存使用率（%）
                    "used": round(vm.used / 1024 / 1024, 2),  # 系统已用内存（MB）
                    "total": round(vm.total / 1024 / 1024, 2),  # 系统总内存（MB）
                },
                "disk": {
                    "percent": round(disk.percent, 2),  # 磁盘空间使用率（%）
                    "used": round(disk.used / 1024 / 1024 / 1024, 2),  # 已用（GB）
                    "total": round(disk.total / 1024 / 1024 / 1024, 2),  # 总量（GB）
                    "free": round(disk.free / 1024 / 1024 / 1024, 2),  # 剩余（GB）
                },
                "load": {
                    "load1": round(load1, 2),
                    "load5": round(load5, 2),
                    "load15": round(load15, 2),
                },
                "swap": {
                    "percent": round(swap.percent, 2),  # Swap使用率（%）
                    "used": round(swap.used / 1024 / 1024, 2),  # 已用（MB）
                    "total": round(swap.total / 1024 / 1024, 2),  # 总量（MB）
                },
                "loop_lag": _get_loop_lag_snapshot(),
                "cpu": {
                    "system": round(system_cpu, 2),
                    "process": round(process_cpu, 2),
                    "process_system_percent": round(process_cpu / self._cpu_count, 2) if self._cpu_count else 0,
                    "count": self._cpu_count,
                },
                "threads": threads,
                "threads_peak": threads_peak,
                "threads_delta": threads_delta,
                "threads_threshold": _get_threads_threshold(),
                "uptime": round(time.time() - self._process.create_time(), 2),
                "fd": fd_info,
                "inode": inode_info,
            }
        except Exception as e:
            logger.error(f"采集资源指标失败: {e}")
            return {
                "timestamp": time.time(),
                "error": str(e),
            }


    def get_system_info(self) -> Dict[str, Any]:
        """
        获取系统信息

        Returns:
            Dict: 系统基本信息
        """
        from core.settings import BASE_DIR
        try:
            return {
                "platform": platform.system(),
                "cpu_count": self._cpu_count,
                "cpu_freq": psutil.cpu_freq()._asdict() if psutil.cpu_freq() else None,
                "memory_total": round(psutil.virtual_memory().total / 1024 / 1024 / 1024, 2),
                "disk_usage": {
                    str(BASE_DIR): psutil.disk_usage(str(BASE_DIR))._asdict()
                },
            }
        except Exception as e:
            logger.error(f"获取系统信息失败: {e}")
            return {"error": str(e)}


    def check_thresholds(self, metrics: Dict[str, Any], thresholds: Optional[Dict[str, float]] = None) -> list:
        """
        检查指标是否超过阈值

        Args:
            metrics: 资源指标
            thresholds: 自定义阈值，默认使用内置阈值

        Returns:
            list: 告警信息列表
        """
        # 从settings.py加载阈值
        from core.settings import MONITOR_THRESHOLDS, RESOURCE_CPU_SAMPLE_INTERVAL
        resource_thresholds = MONITOR_THRESHOLDS.get('resource', {})
        
        default_thresholds = {
            "cpu": resource_thresholds.get('cpu', 80.0),
            "memory": resource_thresholds.get('memory', 80.0),
            "threads": resource_thresholds.get('threads', 200),
            "disk": resource_thresholds.get('disk', 85.0),
            "load": resource_thresholds.get('load') or (self._cpu_count * 2 if self._cpu_count else 4.0),
            "swap": resource_thresholds.get('swap', 50.0),
            "loop_lag": resource_thresholds.get('loop_lag', 1.0),
            "fd": resource_thresholds.get('fd', 70.0),       # 进程 fd 占用软限制百分比阈值
            "inode": resource_thresholds.get('inode', 80.0), # 应用所在挂载点 inode 使用率阈值
        }
        check_thresholds = thresholds or default_thresholds
        alerts = []

        if "cpu" in check_thresholds and "cpu" in metrics:
            # get_current_metrics 用 0.01s 快照供图表展示瞬时趋势，
            # 告警判断改用 RESOURCE_CPU_SAMPLE_INTERVAL 平滑窗口重新采样，
            # 与 resource_monitor._monitor_loop 口径一致，避免亚秒尖峰误报。
            try:
                import psutil
                cpu_system = psutil.cpu_percent(interval=RESOURCE_CPU_SAMPLE_INTERVAL)
            except Exception:
                cpu_system = metrics["cpu"].get("system", 0)
            if cpu_system > check_thresholds["cpu"]:
                alerts.append(f"系统CPU使用率 ({cpu_system:.1f}%) 超过阈值 ({check_thresholds['cpu']}%)")

        if "memory" in check_thresholds and "memory" in metrics:
            mem_percent = metrics["memory"].get("percent", 0)
            if mem_percent > check_thresholds["memory"]:
                alerts.append(f"系统内存使用率 ({mem_percent}%) 超过阈值 ({check_thresholds['memory']}%)")

        if "disk" in check_thresholds and "disk" in metrics:
            disk_percent = metrics["disk"].get("percent", 0)
            if disk_percent > check_thresholds["disk"]:
                alerts.append(f"磁盘空间使用率 ({disk_percent}%) 超过阈值 ({check_thresholds['disk']}%)")

        if "load" in check_thresholds and "load" in metrics:
            load5 = metrics["load"].get("load5", 0)
            if load5 > check_thresholds["load"]:
                alerts.append(f"系统负载 load5 ({load5}) 超过阈值 ({check_thresholds['load']})")

        if "swap" in check_thresholds and "swap" in metrics:
            swap_percent = metrics["swap"].get("percent", 0)
            if swap_percent > check_thresholds["swap"]:
                alerts.append(f"Swap使用率 ({swap_percent}%) 超过阈值 ({check_thresholds['swap']}%)")

        if "loop_lag" in check_thresholds and metrics.get("loop_lag"):
            lag = metrics["loop_lag"].get("avg_60s", 0)
            if lag > check_thresholds["loop_lag"]:
                alerts.append(f"事件循环阻塞60秒平均 ({lag:.2f}秒) 超过阈值 ({check_thresholds['loop_lag']}秒)")

        if "threads" in check_thresholds:
            threads = metrics.get("threads", 0)
            if threads > check_thresholds["threads"]:
                alerts.append(f"线程数 ({threads}) 超过阈值 ({check_thresholds['threads']})")

        # 进程文件描述符告警：percent 为 None 时跳过（Windows 或拿不到 rlimit 的场景）
        if "fd" in check_thresholds and metrics.get("fd"):
            fd_percent = metrics["fd"].get("percent")
            if fd_percent is not None and fd_percent > check_thresholds["fd"]:
                fd_current = metrics["fd"].get("current", "?")
                fd_soft = metrics["fd"].get("soft", "?")
                alerts.append(
                    f"进程文件描述符使用率 ({fd_percent:.1f}%, {fd_current}/{fd_soft}) "
                    f"超过阈值 ({check_thresholds['fd']}%)"
                )

        # inode 使用率告警：inode 为 None 时跳过（Windows）
        if "inode" in check_thresholds and metrics.get("inode"):
            inode_percent = metrics["inode"].get("percent", 0)
            if inode_percent > check_thresholds["inode"]:
                inode_used = metrics["inode"].get("used", "?")
                inode_total = metrics["inode"].get("total", "?")
                alerts.append(
                    f"inode 使用率 ({inode_percent:.1f}%, {inode_used}/{inode_total}) "
                    f"超过阈值 ({check_thresholds['inode']}%)"
                )

        return alerts

    def get_network_metrics(self) -> Dict[str, Any]:
        """
        获取网络 I/O 指标

        Returns:
            Dict: 包含各网络接口的发送/接收字节数、数据包数等指标
        """
        try:
            # 获取所有网络接口的 I/O 统计
            io_counters = psutil.net_io_counters(pernic=True)

            interfaces = {}
            for interface, counters in io_counters.items():
                # 过滤掉虚拟接口和回环接口（Windows）
                if interface.startswith('Loopback') or interface.startswith('veth'):
                    continue

                interfaces[interface] = {
                    "bytes_sent": counters.bytes_sent,
                    "bytes_recv": counters.bytes_recv,
                    "packets_sent": counters.packets_sent,
                    "packets_recv": counters.packets_recv,
                    "err_in": counters.errin,
                    "err_out": counters.errout,
                    "drop_in": counters.dropin,
                    "drop_out": counters.dropout,
                }

            return {
                "timestamp": time.time(),
                "interfaces": interfaces,
                "total": {
                    "bytes_sent": psutil.net_io_counters().bytes_sent,
                    "bytes_recv": psutil.net_io_counters().bytes_recv,
                    "packets_sent": psutil.net_io_counters().packets_sent,
                    "packets_recv": psutil.net_io_counters().packets_recv,
                    "err_in": psutil.net_io_counters().errin,
                    "err_out": psutil.net_io_counters().errout,
                    "drop_in": psutil.net_io_counters().dropin,
                    "drop_out": psutil.net_io_counters().dropout,
                }
            }
        except Exception as e:
            logger.error(f"采集网络指标失败: {e}")
            return {"error": str(e)}

    def get_network_bandwidth(self) -> Dict[str, Any]:
        """
        获取实时网络带宽（需要两次调用计算差值）

        Returns:
            Dict: 包含各网络接口的上传/下载带宽
        """
        current_stats = psutil.net_io_counters(pernic=True)
        current_total = psutil.net_io_counters()
        current_time = time.time()

        # 使用类级别的静态变量（跨请求共享）
        if ResourceCollector._class_last_network_stats is None or ResourceCollector._class_last_network_total is None:
            ResourceCollector._class_last_network_stats = current_stats
            ResourceCollector._class_last_network_total = current_total
            ResourceCollector._class_last_network_timestamp = current_time
            return {"message": "首次采样，等待下一次"}

        # 计算时间差
        time_diff = current_time - ResourceCollector._class_last_network_timestamp
        if time_diff < 0.1:
            return {"message": "采样间隔过短"}

        bandwidth = {}
        for interface, counters in current_stats.items():
            # 过滤掉虚拟接口和回环接口（Windows）
            if interface.startswith('Loopback') or interface.startswith('veth') or interface.startswith('蓝牙'):
                continue

            if interface not in ResourceCollector._class_last_network_stats:
                continue

            last = ResourceCollector._class_last_network_stats[interface]
            bandwidth[interface] = {
                "bps_sent": round((counters.bytes_sent - last.bytes_sent) / time_diff, 2),
                "bps_recv": round((counters.bytes_recv - last.bytes_recv) / time_diff, 2),
                "pps_sent": round((counters.packets_sent - last.packets_sent) / time_diff, 2),
                "pps_recv": round((counters.packets_recv - last.packets_recv) / time_diff, 2),
            }

        # 计算总带宽（使用正确的上次总计统计）
        total_bandwidth = {
            "bps_sent": round((current_total.bytes_sent - ResourceCollector._class_last_network_total.bytes_sent) / time_diff, 2),
            "bps_recv": round((current_total.bytes_recv - ResourceCollector._class_last_network_total.bytes_recv) / time_diff, 2),
            "pps_sent": round((current_total.packets_sent - ResourceCollector._class_last_network_total.packets_sent) / time_diff, 2),
            "pps_recv": round((current_total.packets_recv - ResourceCollector._class_last_network_total.packets_recv) / time_diff, 2),
        }

        # 更新类级别的缓存
        ResourceCollector._class_last_network_stats = current_stats
        ResourceCollector._class_last_network_total = current_total
        ResourceCollector._class_last_network_timestamp = current_time

        return {
            "timestamp": current_time,
            "interval": round(time_diff, 2),
            "interfaces": bandwidth,
            "total": total_bandwidth,
        }
