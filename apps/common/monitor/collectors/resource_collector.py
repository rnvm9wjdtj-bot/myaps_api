"""
资源指标采集器

采集 CPU、内存、线程等系统资源指标
"""

import os
import re
import time
import platform
import psutil
from typing import Dict, Any, Optional
from globalobjects import logger as log_config
from apps.common.utils.proc_metrics import (
    collect_fd_info as _collect_fd_info,
    DiskIOSampler,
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


# ---------------------------------------------------------------------------
# OS 详细信息采集（跨平台）
# ---------------------------------------------------------------------------

def _detect_linux_server_or_desktop() -> str:
    """
    启发式判定 Linux 是 Server 还是 Desktop。

    判定规则（命中任一即视为 Desktop）：
    1. /etc/systemd/system/default.target 指向 graphical.target
    2. 存在活跃的 X/Wayland/GUI 桌面进程（精确名或子串匹配）

    返回：'Server' / 'Desktop' / 'Unknown'（探测失败时）
    """
    # 规则 1：systemd 默认 target
    try:
        target_link = '/etc/systemd/system/default.target'
        if os.path.islink(target_link):
            resolved = os.readlink(target_link)
            if 'graphical' in resolved:
                return 'Desktop'
            if 'multi-user' in resolved:
                return 'Server'
    except Exception:
        pass

    # 规则 2：扫描活跃进程名，匹配常见 GUI 桌面进程
    # 精确名（如传统 X 服务进程名就叫 'X'）
    exact_names = {'Xorg', 'Xwayland', 'X', 'plasmashell', 'gnome-shell'}
    # 子串标记（覆盖 kwin_x11 / kwin_wayland / xfce4-session / mate-session 等带后缀变体）
    substr_markers = ('kwin', 'xfce4', 'mate-session', 'cinnamon', 'lxsession')
    try:
        for proc in psutil.process_iter(['name']):
            name = (proc.info.get('name') or '').strip()
            if not name:
                continue
            if name in exact_names or name.lower().startswith(substr_markers):
                return 'Desktop'
    except Exception:
        pass

    # 未命中任何 Desktop 特征 → 默认 Server（绝大多数服务器场景）
    return 'Server'


# OS 版本信息在进程生命周期内基本不变，模块级缓存避免每次采集重复探测
# （尤其 Linux 分支的进程扫描），首次调用后直接返回缓存结果
_os_detail_cache: Optional[str] = None

# Windows Server 内核 build 号 → 产品年份映射（桌面版不需要：release 字段即 '10'/'11'）
_WIN_SERVER_BUILD_MAP = {
    14393: '2016',
    17763: '2019',
    20348: '2022',
    25398: '2023',  # Server 2022 Azure Edition
    26100: '2025',
}


def _compute_os_detail() -> str:
    """
    实际探测 OS 详细版本信息，返回适合 badge 显示的简短字符串。
    仅供 _get_os_detail 缓存包装调用，业务代码请勿直接使用。

    Returns:
        跨平台简短版本描述，例如：
        - 'Ubuntu 22.04 LTS (Server)'
        - 'Windows Server 2022'
        - 'Windows 11'
        - 'macOS 12.6'
        探测失败时回退到 platform.system()
    """
    system = platform.system()

    if system == 'Linux':
        try:
            # Python 3.10+ 提供 freedesktop_os_release，返回 /etc/os-release 解析结果
            info = platform.freedesktop_os_release()
            pretty = info.get('PRETTY_NAME', '') or ''
            # 去掉补丁号（如 "22.04.3 LTS" → "22.04 LTS"）以缩短显示
            pretty = re.sub(r'^([\w\s]+)\s+(\d+\.\d+)\.\d+', r'\1 \2', pretty).strip()
            if pretty:
                flavor = _detect_linux_server_or_desktop()
                if flavor == 'Desktop':
                    return f"{pretty} (Desktop)"
                elif flavor == 'Server':
                    return f"{pretty} (Server)"
                return pretty
        except Exception:
            pass
        # 回退：uname + release
        try:
            return f"Linux {platform.release()}"
        except Exception:
            return 'Linux'

    if system == 'Windows':
        try:
            ver = platform.win32_ver()  # (release, version, csd, pttype)
            release, version = ver[0], ver[1]
            edition = platform.win32_edition() or ''
            # Server vs Desktop：edition 以 'Server' 开头即 Server 版
            is_server = edition.lower().startswith('server')
            if is_server:
                # Server 内核版本号停在 10.0，无法表达产品年份；
                # 按 build 号映射为产品年份（如 build 20348 → '2022'），未知 build 回退内核版本号
                try:
                    build = int(version.split('.')[2]) if version else 0
                except (ValueError, IndexError):
                    build = 0
                year = _WIN_SERVER_BUILD_MAP.get(build)
                if year:
                    return f"Windows Server {year}"
                major_minor = '.'.join(version.split('.')[:2]) if version else release
                return f"Windows Server {major_minor}"
            # 桌面版：release 字段即产品大版本（'10' / '11'），比内核版本号更友好
            if release and release in ('10', '11'):
                return f"Windows {release}"
            major_minor = '.'.join(version.split('.')[:2]) if version else release
            return f"Windows {major_minor}"
        except Exception:
            return 'Windows'

    if system == 'Darwin':
        try:
            ver = platform.mac_ver()  # (release, versioninfo, machine)
            if ver[0]:
                return f"macOS {ver[0]}"
        except Exception:
            pass
        return 'macOS'

    # 其它平台（FreeBSD 等）回退
    return system


def _get_os_detail() -> str:
    """
    采集 OS 详细版本信息（带模块级缓存，结果进程生命周期内不变）。

    Returns:
        跨平台简短版本描述，例如：
        - 'Ubuntu 22.04 LTS (Server)'
        - 'Windows Server 2022'
        - 'Windows 11'
        - 'macOS 12.6'
        探测失败时回退到 platform.system()
    """
    global _os_detail_cache
    if _os_detail_cache is None:
        try:
            _os_detail_cache = _compute_os_detail() or platform.system()
        except Exception:
            _os_detail_cache = platform.system()
    return _os_detail_cache


def check_resource_thresholds(metrics: Dict[str, Any], thresholds: Optional[Dict[str, float]] = None) -> list:
    """
    检查资源指标是否超过阈值（模块级纯函数，供 ResourceCollector 和 ResourceMonitor 共同调用）

    Args:
        metrics: 资源指标字典（与 get_current_metrics / get_resource_usage 返回结构一致）
        thresholds: 自定义阈值，默认从 core.settings.MONITOR_THRESHOLDS 加载

    Returns:
        list: 告警信息列表（字符串）

    Note:
        此函数信任调用方传入的 metrics 已完成 CPU 平滑采样（ResourceMonitor 侧）或
        足够快的快照（ResourceCollector 侧），不再自行重采样 CPU。
        如需平滑 CPU，应由采集方在获取 metrics 时完成（psutil.cpu_percent(interval=N)）。
    """
    from core.settings import MONITOR_THRESHOLDS
    resource_thresholds = MONITOR_THRESHOLDS.get('resource', {})

    # 系统 CPU 核心数（用于默认 load 阈值，优先从 metrics['cpu']['count'] 取，fallback 到 psutil）
    _cpu_count = None
    try:
        _cpu_count = metrics.get('cpu', {}).get('count') or psutil.cpu_count()
    except Exception:
        pass

    default_thresholds = {
        "cpu": resource_thresholds.get('cpu', 80.0),
        "memory": resource_thresholds.get('memory', 80.0),
        "threads": resource_thresholds.get('threads', 200),
        "disk": resource_thresholds.get('disk', 85.0),
        "load": resource_thresholds.get('load') or (_cpu_count * 2 if _cpu_count else 4.0),
        "swap": resource_thresholds.get('swap', 50.0),
        "loop_lag": resource_thresholds.get('loop_lag', 1.0),
        "fd": resource_thresholds.get('fd', 70.0),
    }
    active = thresholds or default_thresholds
    alerts = []

    if "cpu" in active and "cpu" in metrics:
        cpu_system = metrics["cpu"].get("system", 0) if isinstance(metrics["cpu"], dict) else metrics.get("cpu", 0)
        if cpu_system > active["cpu"]:
            alerts.append(f"系统CPU使用率 ({cpu_system:.1f}%) 超过阈值 ({active['cpu']}%)")

    if "memory" in active and "memory" in metrics:
        mem_percent = metrics["memory"].get("percent", 0) if isinstance(metrics["memory"], dict) else metrics.get("memory", 0)
        if mem_percent > active["memory"]:
            alerts.append(f"系统内存使用率 ({mem_percent}%) 超过阈值 ({active['memory']}%)")

    if "disk" in active and "disk" in metrics:
        disk_percent = metrics["disk"].get("percent", 0) if isinstance(metrics["disk"], dict) else metrics.get("disk", 0)
        if disk_percent > active["disk"]:
            alerts.append(f"磁盘空间使用率 ({disk_percent}%) 超过阈值 ({active['disk']}%)")

    if "load" in active and "load" in metrics:
        load5 = metrics["load"].get("load5", 0) if isinstance(metrics["load"], dict) else metrics.get("load", 0)
        if load5 > active["load"]:
            alerts.append(f"系统负载 load5 ({load5}) 超过阈值 ({active['load']})")

    if "swap" in active and "swap" in metrics:
        swap_percent = metrics["swap"].get("percent", 0) if isinstance(metrics["swap"], dict) else metrics.get("swap", 0)
        if swap_percent > active["swap"]:
            alerts.append(f"Swap使用率 ({swap_percent}%) 超过阈值 ({active['swap']}%)")

    if "loop_lag" in active and metrics.get("loop_lag"):
        lag = metrics["loop_lag"].get("avg_60s", 0) if isinstance(metrics["loop_lag"], dict) else 0
        if lag > active["loop_lag"]:
            alerts.append(f"事件循环阻塞60秒平均 ({lag:.2f}秒) 超过阈值 ({active['loop_lag']}秒)")

    if "threads" in active:
        threads = metrics.get("threads", 0)
        if threads > active["threads"]:
            alerts.append(f"线程数 ({threads}) 超过阈值 ({active['threads']})")

    # 进程文件描述符告警：percent 为 None 时跳过（Windows 或拿不到 rlimit 的场景）
    if "fd" in active and metrics.get("fd"):
        fd_info = metrics["fd"] if isinstance(metrics["fd"], dict) else {}
        fd_percent = fd_info.get("percent")
        if fd_percent is not None and fd_percent > active["fd"]:
            fd_current = fd_info.get("current", "?")
            fd_soft = fd_info.get("soft", "?")
            alerts.append(
                f"进程文件描述符使用率 ({fd_percent:.1f}%, {fd_current}/{fd_soft}) "
                f"超过阈值 ({active['fd']}%)"
            )

    return alerts



class ResourceCollector:
    """资源指标采集器"""
    
    # 类级别的静态变量，用于网络带宽计算（跨实例共享）
    _class_last_network_stats = None
    _class_last_network_timestamp = None

    # "变化"副指标的时间窗长度（秒）
    _THREADS_DELTA_INTERVAL = 5

    def __init__(self):
        self._process = psutil.Process()
        self._cpu_count = psutil.cpu_count()
        # 磁盘 I/O 吞吐采样器（跨平台，基于两次 disk_io_counters 差值）
        self._disk_io_sampler = DiskIOSampler()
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
            disk_io_info = self._disk_io_sampler.sample()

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
                "disk_io": disk_io_info,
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
            disk_io_info = self._disk_io_sampler.sample()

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
                "disk_io": disk_io_info,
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
            boot_ts = None
            try:
                # psutil.boot_time() 跨平台可用：Linux/macOS/Windows/FreeBSD
                boot_ts = psutil.boot_time()
            except Exception:
                boot_ts = None
            return {
                "platform": platform.system(),
                "os_detail": _get_os_detail(),  # 跨平台详细版本（如 Ubuntu 22.04 LTS (Server)）
                "cpu_count": self._cpu_count,
                "cpu_freq": psutil.cpu_freq()._asdict() if psutil.cpu_freq() else None,
                "memory_total": round(psutil.virtual_memory().total / 1024 / 1024 / 1024, 2),
                "disk_usage": {
                    str(BASE_DIR): psutil.disk_usage(str(BASE_DIR))._asdict()
                },
                "boot_time": boot_ts,  # Unix 时间戳（秒），None 表示不可用
            }
        except Exception as e:
            logger.error(f"获取系统信息失败: {e}")
            return {"error": str(e)}


    def check_thresholds(self, metrics: Dict[str, Any], thresholds: Optional[Dict[str, float]] = None) -> list:
        """
        检查指标是否超过阈值（薄 wrapper，委托给模块级纯函数 check_resource_thresholds）

        注意：get_current_metrics() 用 0.01s 快快照供前端图表，为避免亚秒尖峰误报，
        这里在调用纯函数之前用 RESOURCE_CPU_SAMPLE_INTERVAL 平滑窗口重采样一次 CPU，
        以与 ResourceMonitor._monitor_loop 的口径对齐。

        重要：为避免重采样污染调用方传入的 metrics（它会被 MonitorService 缓存并返回给前端），
        这里先做一层浅拷贝，在副本上修改 cpu.system。
        """
        import copy
        from core.settings import RESOURCE_CPU_SAMPLE_INTERVAL
        # 深拷贝 cpu 分支（嵌套 dict 可能被原地修改），其余字段浅拷贝即可
        work_metrics = copy.deepcopy(metrics) if isinstance(metrics.get("cpu"), dict) else dict(metrics)
        try:
            if "cpu" in work_metrics:
                cpu_system = psutil.cpu_percent(interval=RESOURCE_CPU_SAMPLE_INTERVAL)
                if isinstance(work_metrics["cpu"], dict):
                    work_metrics["cpu"]["system"] = cpu_system
                else:
                    work_metrics["cpu"] = cpu_system
        except Exception:
            pass
        return check_resource_thresholds(work_metrics, thresholds)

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
        current_time = time.time()

        # 使用类级别的静态变量（跨请求共享）
        if ResourceCollector._class_last_network_stats is None:
            ResourceCollector._class_last_network_stats = current_stats
            ResourceCollector._class_last_network_timestamp = current_time
            return {"message": "首次采样，等待下一次"}

        # 计算时间差
        time_diff = current_time - ResourceCollector._class_last_network_timestamp
        if time_diff < 0.1:
            return {"message": "采样间隔过短"}

        def _is_virtual(name: str) -> bool:
            return name.startswith('Loopback') or name.startswith('veth') or name.startswith('蓝牙')

        bandwidth = {}
        # total 改为"过滤后、且上次也存在的接口"差值累加：
        # 避免全量聚合把 docker/veth 等虚拟网卡计入，及其 up/down/重建造成的计数回退
        total_sent = total_recv = total_psent = total_precv = 0.0
        for interface, counters in current_stats.items():
            # 过滤掉虚拟接口和回环接口
            if _is_virtual(interface):
                continue
            last = ResourceCollector._class_last_network_stats.get(interface)
            if last is None:
                continue
            # 差值取 max(0)：累计计数回退/重置（网卡重启、接口重建、计数回绕）时归零，杜绝负速率
            d_sent = max(counters.bytes_sent - last.bytes_sent, 0)
            d_recv = max(counters.bytes_recv - last.bytes_recv, 0)
            d_psent = max(counters.packets_sent - last.packets_sent, 0)
            d_precv = max(counters.packets_recv - last.packets_recv, 0)
            bandwidth[interface] = {
                "bps_sent": round(d_sent / time_diff, 2),
                "bps_recv": round(d_recv / time_diff, 2),
                "pps_sent": round(d_psent / time_diff, 2),
                "pps_recv": round(d_precv / time_diff, 2),
            }
            total_sent += d_sent
            total_recv += d_recv
            total_psent += d_psent
            total_precv += d_precv

        total_bandwidth = {
            "bps_sent": round(total_sent / time_diff, 2),
            "bps_recv": round(total_recv / time_diff, 2),
            "pps_sent": round(total_psent / time_diff, 2),
            "pps_recv": round(total_precv / time_diff, 2),
        }

        # 更新类级别的缓存
        ResourceCollector._class_last_network_stats = current_stats
        ResourceCollector._class_last_network_timestamp = current_time

        return {
            "timestamp": current_time,
            "interval": round(time_diff, 2),
            "interfaces": bandwidth,
            "total": total_bandwidth,
        }
