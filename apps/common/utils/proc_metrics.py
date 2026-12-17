"""
进程/文件系统附加指标采集（fd、inode）。

供 apps.common.monitor.collectors.resource_collector 与
apps.common.utils.resource_monitor 共用，避免两处重复实现导致漂移。
"""

import os
from typing import Any, Dict, Optional


def collect_fd_info(process) -> Optional[Dict[str, Any]]:
    """
    采集进程文件描述符数与软/硬限制。

    Unix/Linux: 使用 resource.getrlimit 获取 RLIMIT_NOFILE。
    Windows:    resource 模块无 RLIMIT_NOFILE，psutil 也不提供进程级 fd 上限，
                仅返回 current，percent 置 None。
    任何异常均返回 None（静默降级，不影响其他指标采集）。
    """
    try:
        current = process.num_fds()
        result: Dict[str, Any] = {"current": current, "soft": None, "hard": None, "percent": None}
        try:
            import resource as _res
            soft, hard = _res.getrlimit(_res.RLIMIT_NOFILE)
            result["soft"] = soft if soft != _res.RLIM_INFINITY else None
            result["hard"] = hard if hard != _res.RLIM_INFINITY else None
            if result["soft"] and result["soft"] > 0:
                result["percent"] = round(current / result["soft"] * 100, 2)
        except Exception:
            # Windows 或容器内拿不到 rlimit 的场景，percent 保持 None
            pass
        return result
    except Exception:
        return None


def collect_inode_info(path: str) -> Optional[Dict[str, Any]]:
    """
    采集 path 所在文件系统的 inode 使用情况。

    仅类 Unix 有 os.statvfs；Windows 下返回 None。
    """
    try:
        st = os.statvfs(path)
        total = st.f_files
        free = st.f_ffree
        used = total - free
        percent = round(used / total * 100, 2) if total else 0.0
        return {"total": total, "free": free, "used": used, "percent": percent}
    except Exception:
        return None