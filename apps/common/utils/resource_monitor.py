import os, time, threading, gc
from globalobjects import logger as log_config
from globalobjects import EVENT_AGGREGATOR
from globalobjects.db_manager import get_db_managers
from globalobjects.db_pool.db_pool_models import check_cooldown
from apps.common.utils.alert_normalize import normalize_alert_message as _normalize_alert_message
from apps.common.utils.proc_metrics import (
    collect_fd_info as _collect_fd_info,
    collect_inode_info as _collect_inode_info,
)

LOG_LEVEL = os.getenv("LOG_LEVEL") or "INFO"
logger = log_config.get_logger(__name__, level=LOG_LEVEL)


def _get_loop_lag_snapshot():
    """获取事件循环阻塞快照，探针未运行时返回None"""
    try:
        from apps.common.monitor.loop_lag import loop_lag_monitor
        snap = loop_lag_monitor.snapshot()
        return snap if snap.get("running") else None
    except Exception:
        return None



class ResourceMonitor:
    """系统资源监控器"""
    
    def __init__(self):
        """初始化资源监控器"""
        self._metrics = {}
        self._last_check = time.time()
        self._last_cleanup = time.time()
        self._running = False
        self._monitor_thread = None
        self._alert_last_ts = {}  # 告警冷却: {alert_key: 上次告警时间戳}，同类告警冷却期内只提醒一次
        
        # 从settings.py加载阈值
        from core.settings import MONITOR_THRESHOLDS, RESOURCE_CLEANUP_CONFIG, RESOURCE_CPU_SAMPLE_INTERVAL
        
        resource_thresholds = MONITOR_THRESHOLDS.get('resource', {})
        self._thresholds = {
            'cpu': resource_thresholds.get('cpu', 80.0),
            'memory': resource_thresholds.get('memory', 80.0),  # 内存使用率阈值（百分比）
            'threads': resource_thresholds.get('threads', 200),
            'disk': resource_thresholds.get('disk', 85.0),  # 磁盘空间使用率阈值（百分比）
            'load': resource_thresholds.get('load') or (os.cpu_count() or 1) * 2,  # 系统负载load5阈值
            'swap': resource_thresholds.get('swap', 50.0),  # Swap使用率阈值（百分比）
            'loop_lag': resource_thresholds.get('loop_lag', 1.0),  # 事件循环阻塞阈值（秒）
            'fd': resource_thresholds.get('fd', 70.0),       # 进程 fd 占用软限制百分比阈值
            'inode': resource_thresholds.get('inode', 80.0), # 应用所在挂载点 inode 使用率阈值
        }
        self._alert_cooldown = resource_thresholds.get('alert_cooldown', 1800)  # 同类告警冷却/提醒间隔（秒）
        
        self._cleanup_interval = RESOURCE_CLEANUP_CONFIG.get('interval', 300)
        self._cleanup_thresholds = {
            'memory': RESOURCE_CLEANUP_CONFIG.get('memory_threshold', 600.0)
        }
        self._cpu_sample_interval = RESOURCE_CPU_SAMPLE_INTERVAL
    
    def get_resource_usage(self):
        """获取系统资源使用情况
        
        Returns:
            dict: 资源使用情况
        """
        try:
            import psutil
            process = psutil.Process()
            memory = process.memory_info()
            vm = psutil.virtual_memory()
            vm_percent = round(vm.used / vm.total * 100, 2) if vm.total else 0
            # 获取系统CPU使用率（采样窗口加长以减少瞬时尖峰污染，作为系统CPU告警依据）
            system_cpu = psutil.cpu_percent(interval=self._cpu_sample_interval)
            # 获取进程CPU使用率（相对于所有核心，基于上次调用基线，监控循环间隔内均值）
            process_cpu = process.cpu_percent(interval=0.0)
            threads = process.num_threads()
            # 获取CPU核心数
            cpu_count = psutil.cpu_count()
            # 计算进程CPU使用率（相对于系统总CPU，供展示/调试，不参与告警判断）
            process_cpu_system_percent = process_cpu / (cpu_count or 1)
            # 磁盘/负载/swap 系统级指标（磁盘统计应用根目录所在文件系统，兼容独立挂载点/容器）
            from core.settings import BASE_DIR
            disk = psutil.disk_usage(str(BASE_DIR))
            load1, load5, load15 = psutil.getloadavg()
            swap = psutil.swap_memory()
            fd_info = _collect_fd_info(process)
            inode_info = _collect_inode_info(str(BASE_DIR))

            # 添加详细日志
            logger.debug(f"CPU使用率调试: 系统CPU={system_cpu}%, 进程CPU={process_cpu}%, 核心数={cpu_count}, 进程相对系统={process_cpu_system_percent:.2f}%")

            return {
                'timestamp': time.time(),
                'memory': {
                    'rss': memory.rss / 1024 / 1024,  # MB
                    'vms': memory.vms / 1024 / 1024,  # MB
                    'percent': vm_percent,  # 系统内存使用率（百分比）
                },
                'disk': {
                    'percent': disk.percent,  # 磁盘空间使用率（%）
                    'used': disk.used / 1024 / 1024 / 1024,  # GB
                    'total': disk.total / 1024 / 1024 / 1024,  # GB
                    'free': disk.free / 1024 / 1024 / 1024,  # GB
                },
                'load': {
                    'load1': round(load1, 2),
                    'load5': round(load5, 2),
                    'load15': round(load15, 2),
                },
                'swap': {
                    'percent': swap.percent,  # Swap使用率（%）
                    'used': swap.used / 1024 / 1024,  # MB
                    'total': swap.total / 1024 / 1024,  # MB
                },
                'loop_lag': _get_loop_lag_snapshot(),
                'cpu': {
                    'process': process_cpu,  # 进程CPU使用率（相对于单个核心）
                    'process_system_percent': process_cpu_system_percent,  # 进程CPU使用率（相对于系统）
                    'system': system_cpu  # 系统CPU使用率
                },
                'threads': threads,
                'cpu_count': cpu_count,
                'uptime': time.time() - process.create_time(),
                'fd': fd_info,
                'inode': inode_info,
            }
        except ImportError:
            logger.warning("psutil not installed, resource monitoring disabled")
            return {
                'timestamp': time.time(),
                'error': 'psutil not installed'
            }
        except Exception as e:
            logger.fail("资源监控", "", str(e))
            return {
                'timestamp': time.time(),
                'error': str(e)
            }
    
    def check_thresholds(self, usage=None, thresholds=None):
        """检查资源使用是否超过阈值
        
        Args:
            usage: 资源使用情况，如果为None则自动获取
            thresholds: 自定义阈值
            
        Returns:
            list: 告警信息列表
        """
        if usage is None:
            usage = self.get_resource_usage()
        alerts = []
        
        check_thresholds = thresholds or self._thresholds
        
        # 检查系统CPU使用率（系统紧张程度，与 resource_collector 口径一致）
        if 'cpu' in check_thresholds:
            if isinstance(usage.get('cpu'), dict):
                system_cpu_percent = usage['cpu'].get('system', 0)
                if system_cpu_percent > check_thresholds['cpu']:
                    alerts.append(f"系统CPU使用率 ({system_cpu_percent:.1f}%) 超过阈值 ({check_thresholds['cpu']}%)")
            else:
                if usage.get('cpu', 0) > check_thresholds['cpu']:
                    alerts.append(f"系统CPU使用率 ({usage.get('cpu', 0)}%) 超过阈值 ({check_thresholds['cpu']}%)")
        
        if 'memory' in check_thresholds:
            memory_info = usage.get('memory', {})
            if isinstance(memory_info, dict) and memory_info.get('percent') is not None:
                memory_percent = memory_info['percent']
            else:
                import psutil
                _vm = psutil.virtual_memory()
                memory_percent = round(_vm.used / _vm.total * 100, 2) if _vm.total else 0
            if memory_percent > check_thresholds['memory']:
                alerts.append(f"系统内存使用率 ({memory_percent:.2f}%) 超过阈值 ({check_thresholds['memory']}%)")
        
        if 'threads' in check_thresholds and usage.get('threads', 0) > check_thresholds['threads']:
            alerts.append(f"线程数 ({usage['threads']}) 超过阈值 ({check_thresholds['threads']})")

        if 'disk' in check_thresholds and 'disk' in usage:
            disk_percent = usage['disk'].get('percent', 0)
            if disk_percent > check_thresholds['disk']:
                alerts.append(f"磁盘空间使用率 ({disk_percent:.2f}%) 超过阈值 ({check_thresholds['disk']}%)")

        if 'load' in check_thresholds and 'load' in usage:
            load5 = usage['load'].get('load5', 0)
            if load5 > check_thresholds['load']:
                alerts.append(f"系统负载 load5 ({load5}) 超过阈值 ({check_thresholds['load']})")

        if 'swap' in check_thresholds and 'swap' in usage:
            swap_percent = usage['swap'].get('percent', 0)
            if swap_percent > check_thresholds['swap']:
                alerts.append(f"Swap使用率 ({swap_percent:.2f}%) 超过阈值 ({check_thresholds['swap']}%)")

        if 'loop_lag' in check_thresholds and usage.get('loop_lag'):
            lag = usage['loop_lag'].get('avg_60s', 0)
            if lag > check_thresholds['loop_lag']:
                alerts.append(f"事件循环阻塞60秒平均 ({lag:.2f}秒) 超过阈值 ({check_thresholds['loop_lag']}秒)")

        # 进程文件描述符告警：percent 为 None 时跳过（Windows 或拿不到 rlimit 的场景）
        if 'fd' in check_thresholds and usage.get('fd'):
            fd_percent = usage['fd'].get('percent')
            if fd_percent is not None and fd_percent > check_thresholds['fd']:
                fd_current = usage['fd'].get('current', '?')
                fd_soft = usage['fd'].get('soft', '?')
                alerts.append(
                    f"进程文件描述符使用率 ({fd_percent:.1f}%, {fd_current}/{fd_soft}) "
                    f"超过阈值 ({check_thresholds['fd']}%)"
                )

        # inode 使用率告警：inode 为 None 时跳过（Windows）
        if 'inode' in check_thresholds and usage.get('inode'):
            inode_percent = usage['inode'].get('percent', 0)
            if inode_percent > check_thresholds['inode']:
                inode_used = usage['inode'].get('used', '?')
                inode_total = usage['inode'].get('total', '?')
                alerts.append(
                    f"inode 使用率 ({inode_percent:.1f}%, {inode_used}/{inode_total}) "
                    f"超过阈值 ({check_thresholds['inode']}%)"
                )

        return alerts
    
    def start_monitoring(self, interval=60):
        """开始资源监控
        
        Args:
            interval: 监控间隔（秒）
        """
        if not self._running:
            self._running = True
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop, 
                args=(interval,),
                daemon=True,
                name='resource-monitor'
            )
            self._monitor_thread.start()
            logger.info("✅ 资源监控已启动")
        else:
            logger.info("⚠️ 资源监控已经在运行")
    
    def _cleanup_resources(self):
        """清理系统资源"""
        try:
            logger.debug("开始资源清理...")
            
            # 1. 清理事件缓冲区
            if EVENT_AGGREGATOR:
                try:
                    # 遍历所有事件聚合器并刷新
                    for event_type, aggregator in getattr(EVENT_AGGREGATOR, "_aggregators", {}).items():
                        if hasattr(aggregator, "flush_now"):
                            aggregator.flush_now()
                    logger.debug("事件缓冲区清理完成")
                except Exception as e:
                    logger.error(f"清理事件缓冲区异常: {e}")
            
            # 2. 触发垃圾回收
            collected = gc.collect()
            logger.debug(f"垃圾回收完成，回收对象数: {collected}")
            
            # 3. 检查并清理其他资源
            # 这里可以添加其他资源清理逻辑
            
            self._last_cleanup = time.time()
            logger.debug("资源清理完成")
        except Exception as e:
            logger.error(f"资源清理异常: {e}")
    
    def _monitor_loop(self, interval):
        """监控循环"""
        while self._running:
            try:
                usage = self.get_resource_usage()
                alerts = self.check_thresholds(usage=usage)
                
                # 记录资源使用情况
                if 'error' not in usage:
                    if isinstance(usage.get('cpu'), dict):
                        logger.debug(f"资源使用: 系统CPU={usage['cpu']['system']}%, 进程CPU={usage['cpu']['process_system_percent']:.2f}%, 内存={usage['memory']['rss']:.2f}MB, 线程={usage['threads']}, CPU核心数={usage.get('cpu_count', 'N/A')}")
                    else:
                        logger.debug(f"资源使用: CPU={usage.get('cpu', 0)}%, 内存={usage['memory']['rss']:.2f}MB, 线程={usage['threads']}")
                
                # 处理告警（归一化类别 + 冷却抑制：同类告警在冷却期内只 WARNING 一次，其余降级 DEBUG，防刷屏）
                current_alert_keys = set()
                for alert in alerts:
                    # 归一化告警类别（去掉冒号后内容、括号内数值与数字），同类告警归一为同一 key
                    alert_key = _normalize_alert_message(alert)
                    current_alert_keys.add(alert_key)
                    if check_cooldown(self._alert_last_ts, alert_key, self._alert_cooldown):
                        logger.warning(f"资源告警: {alert}")
                    else:
                        logger.debug(f"资源告警(冷却中，抑制输出): {alert}")

                # 记录恢复的告警（之前超阈值、本轮已回到正常范围），并清除冷却以便下次立即告警
                for alert_key in list(self._alert_last_ts.keys()):
                    if alert_key not in current_alert_keys:
                        logger.info(f"资源告警恢复: {alert_key} 已回到正常范围")
                        del self._alert_last_ts[alert_key]
                
                # 检查是否需要进行资源清理
                current_time = time.time()
                if (current_time - self._last_cleanup >= self._cleanup_interval) or \
                   (not 'error' in usage and usage.get('memory', {}).get('rss', 0) >= self._cleanup_thresholds['memory']):
                    # 执行资源清理
                    try:
                        # 直接执行同步清理操作
                        self._cleanup_resources()
                    except Exception as e:
                        logger.error(f"执行资源清理异常: {e}")
            except Exception as e:
                logger.fail("资源监控", "", str(e))
            
            # 等待下一次检查
            for _ in range(interval):
                if not self._running:
                    break
                time.sleep(1)
    
    def stop_monitoring(self):
        """停止资源监控"""
        if self._running:
            self._running = False
            if self._monitor_thread:
                self._monitor_thread.join(timeout=5)
            logger.info("✅ 资源监控已停止")
        else:
            logger.info("⚠️ 资源监控已经停止")
    
    def set_thresholds(self, **thresholds):
        """设置资源阈值
        
        Args:
            thresholds: 阈值参数
        """
        self._thresholds.update(thresholds)
        logger.info(f"资源阈值已更新: {self._thresholds}")
    
    def get_status(self):
        """获取监控状态
        
        Returns:
            dict: 监控状态
        """
        return {
            'running': self._running,
            'thresholds': self._thresholds,
            'last_check': self._last_check,
            'current_usage': self.get_resource_usage()
        }

# 全局资源监控器实例
resource_monitor = ResourceMonitor()

# 应用退出时停止监控
import atexit
def _cleanup_resource_monitor():
    try:
        resource_monitor.stop_monitoring()
    except Exception as e:
        logger.fail("资源监控清理", "", str(e))

atexit.register(_cleanup_resource_monitor)