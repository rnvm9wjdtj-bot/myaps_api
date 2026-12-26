import os, asyncio, inspect, atexit, json, time, threading
from fastapi import FastAPI

from typing import Dict, List, Callable, Any, Optional
from functools import wraps

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED, EVENT_JOB_EXECUTED, EVENT_JOB_SUBMITTED

from globalobjects import logger as log_config
from apps.common.utils.thread_pool_manager import global_pool_manager
from core.settings import TIMEZONE_NAME


LOG_LEVEL = os.getenv("LOG_LEVEL") or "INFO"
# 获取统一日志器
logger = log_config.get_logger(__name__, level=LOG_LEVEL)

# Redis键名，用于存储调度器状态
SCHEDULER_STATUS_REDIS_KEY = "myaps:scheduler:status"
SCHEDULER_STATUS_EXPIRE = 60  # Redis中状态过期时间（秒）

class TaskRegistry:
    """任务注册表，用于收集和管理所有定时任务"""
    
    def __init__(self):
        self.tasks: List[Dict[str, Any]] = []
    
    def _get_description(self, description: Optional[str], func: Callable) -> str:
        """
        获取任务描述，优先级从高到低：
        1. 显式传入的 description 参数
        2. 函数的 description 属性
        3. 函数的 description 参数默认值
        4. 函数的 docstring
        5. 模块名.类名.函数名（如果有类）或模块名.函数名

        Args:
            description: 显式传入的描述
            func: 被注册的函数

        Returns:
            描述字符串
        """
        if description is not None:
            return description

        # 尝试获取函数的 description 属性
        if hasattr(func, 'description') and func.description:
            return func.description

        # 尝试获取函数的 description 参数默认值
        try:
            sig = inspect.signature(func)
            if 'description' in sig.parameters:
                param = sig.parameters['description']
                if param.default is not inspect.Parameter.empty and param.default:
                    return param.default
        except (ValueError, TypeError):
            pass

        # 尝试获取函数的 docstring
        if func.__doc__:
            first_line = func.__doc__.strip().split('\n')[0]
            if first_line:
                return first_line

        # 构建兜底的描述
        parts = []

        # 添加模块名（只取最后一部分）
        module = inspect.getmodule(func)
        if module and module.__name__:
            module_name = module.__name__.split('.')[-1]
            parts.append(module_name)

        # 解析 qualname 获取类名和函数名
        qualname_parts = func.__qualname__.split('.')
        if len(qualname_parts) > 1:
            # 有类名
            class_name = qualname_parts[-2]
            func_name = qualname_parts[-1]
            parts.append(class_name)
            parts.append(func_name)
        else:
            # 没有类名，只有函数名
            parts.append(qualname_parts[0])

        return '.'.join(parts)
    
    def register(self, func: Callable, trigger: str, **trigger_args):
        """注册定时任务"""
        # 从trigger_args中提取description参数
        description = trigger_args.pop('description', None)
        # 移除可能存在的extra参数，避免传递给CronTrigger
        trigger_args.pop('extra', None)
        # 提取手动触发开关：不能留在 trigger_args 里，否则会被当作 trigger 参数传给 APScheduler 报错
        allow_manual_trigger = trigger_args.pop('allow_manual_trigger', True)
        
        # 智能推导 description
        resolved_description = self._get_description(description, func)
        
        task_info = {
            'func': func,
            'trigger': trigger,
            'trigger_args': trigger_args,
            'module': inspect.getmodule(func).__name__,
            'func_name': func.__name__,
            'description': resolved_description,
            'allow_manual_trigger': bool(allow_manual_trigger)
        }
        self.tasks.append(task_info)
        logger.success("定时任务注册", f"{task_info['module']}.{task_info['func_name']}", f"描述: {resolved_description}")
        return func

# 全局任务注册表
task_registry = TaskRegistry()

class SchedulerManager:
    """调度器管理类"""
    
    def __init__(self):
        self.scheduler: Optional[BackgroundScheduler] = None
        self._initialized = False
        self.main_loop: Optional[asyncio.AbstractEventLoop] = None
        self._job_execution_history = {}  # 存储任务的执行历史记录，格式: {job_id: [{time: datetime, error: str or None}, ...]}
        self._running_job_ids = set()  # 正在执行的 job_id 集合（EVENT_JOB_SUBMITTED 加入，EVENT_JOB_EXECUTED/ERROR 移除）
        self._job_errors = {}  # 存储任务的最后错误信息
        self._job_descriptions = {}  # 存储任务的描述信息
        self._job_allow_manual = {}  # 存储任务是否允许前端手动触发，格式: {job_id: bool}
        self._redis_client = None  # Redis客户端
        self._sync_task: Optional[asyncio.Task] = None  # 后台同步任务
        self._sync_running = False  # 同步任务运行标志
        self._sync_pending = False  # 事件驱动同步是否在执行中，避免高频事件堆积线程池任务
        self._misfire_count = 0  # 任务错过执行（misfire）累计次数
        self._timeout_count = 0  # 任务执行超时被强制中止累计次数
        self._error_count = 0  # 任务执行异常累计次数
        # 执行耗时累计（Wrapper 内打点，async/sync 两条路径都会调用）
        self._execution_lock = threading.Lock()
        self._total_executions = 0  # 执行总次数（含成功/失败/超时）
        self._total_duration = 0.0  # 累计执行时长（秒）
        self._MAX_DURATIONS = 200   # 滚动窗口长度，避免长期运行后 list 膨胀
        self._execution_durations = []  # 最近 N 次耗时，取窗口平均
        
    def set_main_loop(self, loop: asyncio.AbstractEventLoop):
        self.main_loop = loop
        logger.success("事件循环", "", "已设置主应用事件循环")
        
    def init_scheduler(self) -> bool:
        """初始化调度器并添加所有注册的任务"""
        try:
            # 配置调度器
            jobstores = {
                'default': MemoryJobStore()
            }
            
            executors = {
                'default': ThreadPoolExecutor(20),  # 增加线程数支持更多任务
                'asyncio': AsyncIOExecutor(),  # 用于异步任务
            }
            job_defaults = {
                'coalesce': True,
            'max_instances': 1,  # 限制为1个实例，避免并发问题
            'misfire_grace_time': 60  # 减少宽限期
            }
            
            self.scheduler = AsyncIOScheduler(
                jobstores=jobstores,
                executors=executors,
                job_defaults=job_defaults,
                timezone=TIMEZONE_NAME
            )
            
            # 添加事件监听
            self.scheduler.add_listener(self._job_error_listener, EVENT_JOB_ERROR | EVENT_JOB_MISSED | EVENT_JOB_EXECUTED | EVENT_JOB_SUBMITTED)
            
            # 添加所有注册的任务
            self._add_registered_jobs()
            
            self._initialized = True
            logger.success("调度器初始化", f"self.scheduler", f"共注册{len(task_registry.tasks)}个定时任务")
            return True
            
        except Exception as e:
            logger.fail("调度器初始化", f"self.scheduler", str(e))
            return False
    
    def _add_registered_jobs(self):
        """添加所有注册的任务到调度器"""
        if not self.scheduler:
            return
            
        # 去重任务，避免重复注册
        seen_tasks = set()
        seen_task_signatures = set()
        for i, task_info in enumerate(task_registry.tasks):
            try:
                # 创建唯一的任务标识
                task_key = f"{task_info['module']}_{task_info['func_name']}"
                
                # 创建任务签名，包含函数名和执行时间参数，用于检测功能重复的任务
                # 对于cron任务，使用trigger_args的关键参数作为签名的一部分
                if task_info['trigger'] == 'cron':
                    # 提取cron任务的关键参数
                    cron_args = []
                    for key in ['second', 'minute', 'hour', 'day', 'month', 'day_of_week']:
                        if key in task_info['trigger_args']:
                            cron_args.append(f"{key}={task_info['trigger_args'][key]}")
                    cron_args.sort()  # 确保参数顺序一致
                    task_signature = f"{task_info['func_name']}_cron_{'_'.join(cron_args)}"
                else:
                    # 对于其他类型的任务，使用函数名和触发器类型
                    task_signature = f"{task_info['func_name']}_{task_info['trigger']}"
                
                # 检查任务是否已存在
                if task_key in seen_tasks:
                    logger.warning_msg("任务注册", f"{task_key} 任务已存在，跳过重复注册")
                    continue
                
                # 检查是否存在功能重复的任务（相同函数名和执行时间）
                if task_signature in seen_task_signatures:
                    logger.warning_msg("任务注册", f"{task_key} 存在功能重复的任务，跳过注册")
                    continue
                
                seen_tasks.add(task_key)
                seen_task_signatures.add(task_signature)
                
                # 稳定ID：module_func_name（task_key 已去重保证唯一），不依赖注册顺序索引
                job_id = task_key
                
                # 包装函数，添加错误处理
                logger.start(f"添加任务到调度器", f"任务名: {task_info['module']}.{task_info['func_name']}", to_file=True)
                safe_func = self._create_safe_function(task_info['func'])
                logger.success(f"安全函数创建", f"任务名: {task_info['module']}.{task_info['func_name']}", to_file=True)
                
                # 准备任务参数
                job_kwargs = {
                    'func': safe_func,
                    'trigger': task_info['trigger'],
                    'id': job_id,
                    'name': f"{task_info['module']}.{task_info['func_name']}",
                    'replace_existing': True,
                    **task_info['trigger_args']
                }
                
                # 为异步任务指定使用 asyncio 执行器
                import inspect
                if inspect.iscoroutinefunction(safe_func):
                    job_kwargs['executor'] = 'asyncio'
                
                # 直接存储描述信息到scheduler_manager的字典中，而不是依赖APScheduler的extra参数
                if 'description' in task_info and task_info['description']:
                    self._job_descriptions[job_id] = task_info['description']

                # 存储手动触发开关（默认 True）
                self._job_allow_manual[job_id] = task_info.get('allow_manual_trigger', True)

                self.scheduler.add_job(**job_kwargs)
                
                logger.success("定时任务添加", job_id, "")
                
            except Exception as e:
                logger.fail("定时任务添加", task_info['func_name'], str(e))
    
    def _get_max_execution_time(self, task_name: str) -> float:
        """获取任务的最大执行时间（基于下一次执行时间）"""
        if not self.scheduler:
            return 300  # 默认5分钟
        
        # 查找对应的任务
        for job in self.scheduler.get_jobs():
            if job.name == task_name:
                next_run = job.next_run_time
                if next_run:
                    import datetime
                    current_time = datetime.datetime.now(job.next_run_time.tzinfo)
                    time_diff = next_run - current_time
                    # 转换为秒，确保至少有30秒的执行时间，最多不超过1小时
                    max_time = max(time_diff.total_seconds() - 10, 30)
                    max_time = min(max_time, 3600)  # 最多1小时
                    # logger.debug(f"任务 {task_name} 的最大执行时间: {max_time:.2f} 秒")
                    return max_time
        
        # 默认最大执行时间：5分钟
        return 300

    def _record_execution(self, duration: float):
        """记录一次定时任务执行（线程安全）

        duration: 本次耗时（秒），成功/失败/超时都会调用。
        """
        if duration < 0:
            return
        with self._execution_lock:
            self._total_executions += 1
            self._total_duration += duration
            durations = self._execution_durations
            durations.append(duration)
            if len(durations) > self._MAX_DURATIONS:
                # 裁剪到窗口大小，避免长期运行 list 膨胀
                del durations[: len(durations) - self._MAX_DURATIONS]

    def _scheduler_stats_snapshot(self) -> Dict[str, Any]:
        """返回执行统计快照（线程安全，只读）"""
        with self._execution_lock:
            total = self._total_executions
            total_dur = self._total_duration
            durations = list(self._execution_durations)
        avg = round(total_dur / total, 3) if total else 0.0
        window_avg = round(sum(durations) / len(durations), 3) if durations else 0.0
        return {
            "execution_total": total,
            "avg_duration": avg,
            "avg_duration_window": window_avg,
        }

    def _create_safe_function(self, func: Callable) -> Callable:
        """创建安全的任务执行函数（包含异常处理、执行时间监控和超时控制）"""
        # 导入必要的模块
        import inspect
        import datetime
        
        # 检查函数是否为异步函数
        is_async = inspect.iscoroutinefunction(func)
        logger.info(f"创建安全函数，函数名: {func.__name__}, 是异步函数: {is_async}")
        
        if is_async:
            @wraps(func)
            async def async_wrapper():
                import time
                start_time = time.time()
                task_module = inspect.getmodule(func).__name__ if inspect.getmodule(func) else func.__module__
                task_name = f"{task_module}.{func.__name__}"
                # 全链路追踪：为本次定时任务执行生成并绑定 trace_id（内部事件链路）
                from globalobjects.trace import new_trace_id
                new_trace_id()
                logger.start(f"异步任务 {task_name}")
                try:
                    # 获取任务的最大执行时间
                    max_execution_time = self._get_max_execution_time(task_name)
                    # 设置超时执行
                    import asyncio
                    result = await asyncio.wait_for(func(), timeout=max_execution_time)
                    execution_time = time.time() - start_time
                    self._record_execution(execution_time)
                    logger.success("异步任务执行", task_name, f"耗时: {execution_time:.2f} 秒")
                    return result
                except asyncio.TimeoutError:
                    execution_time = time.time() - start_time
                    self._record_execution(execution_time)
                    error_msg = f"执行超时，已强制中止，耗时: {execution_time:.2f} 秒"
                    logger.warning_msg("异步任务执行", task_name, error_msg)
                    # 重新抛出异常，让 APScheduler 触发 EVENT_JOB_ERROR 事件
                    raise
                except Exception as e:
                    execution_time = time.time() - start_time
                    self._record_execution(execution_time)
                    error_msg = f"耗时: {execution_time:.2f} 秒, 错误: {str(e)}"
                    logger.fail("异步任务执行", task_name, error_msg)
                    # 重新抛出异常，让 APScheduler 触发 EVENT_JOB_ERROR 事件
                    raise
            return async_wrapper
        else:
            # 原有的同步函数处理逻辑
            @wraps(func)
            def wrapper():
                import time
                start_time = time.time()
                task_module = inspect.getmodule(func).__name__ if inspect.getmodule(func) else func.__module__
                task_name = f"{task_module}.{func.__name__}"
                # 全链路追踪：为本次定时任务执行生成并绑定 trace_id（内部事件链路）
                from globalobjects.trace import new_trace_id
                new_trace_id()
                logger.start(f"任务 {task_name}")
                try:
                    # 直接执行函数，确保异常能够传播
                    result = func()
                    execution_time = time.time() - start_time
                    self._record_execution(execution_time)
                    logger.success("任务执行", task_name, f"耗时: {execution_time:.2f} 秒")
                    # 执行成功，事件监听器会处理执行记录的添加
                    return result
                except Exception as e:
                    execution_time = time.time() - start_time
                    self._record_execution(execution_time)
                    error_msg = f"耗时: {execution_time:.2f} 秒, 错误: {str(e)}"
                    logger.fail("任务执行", task_name, error_msg)
                    # 执行失败，事件监听器会处理执行记录的添加
                    # 重新抛出异常，让 APScheduler 触发 EVENT_JOB_ERROR 事件
                    raise
            return wrapper

    def _job_error_listener(self, event):
        # 导入事件常量
        from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED, EVENT_JOB_SUBMITTED

        logger.info(f"事件监听器被调用，事件类型: {event.code}, 任务ID: {event.job_id}")

        # 维护正在执行集合：SUBMITTED 加入，EXECUTED/ERROR 移除（真实执行窗口，不依赖 next_run_time 推测）
        if event.code == EVENT_JOB_SUBMITTED:
            self._running_job_ids.add(event.job_id)
            return
        if event.code in (EVENT_JOB_EXECUTED, EVENT_JOB_ERROR):
            self._running_job_ids.discard(event.job_id)
        if event.code == EVENT_JOB_MISSED:
            # MISSED：该轮未真实执行（超过 misfire_grace_time 被调度器跳过），无 SUBMITTED/EXECUTED/ERROR 配对事件。
            # 兜底处理：
            #  1) 清理执行集合，防止 SUBMITTED 残留导致 is_running 永久为 true
            #  2) 补写一条错失记录——前端乐观触发标记依赖「最新 history 时间 >= 触发起点」收敛，
            #     MISSED 不写记录会导致乐观标记永久滞留、全局互斥锁死所有手动触发按钮
            self._running_job_ids.discard(event.job_id)
            import datetime
            if event.job_id not in self._job_execution_history:
                self._job_execution_history[event.job_id] = []
            self._job_execution_history[event.job_id].insert(0, {
                'time': datetime.datetime.now(datetime.timezone.utc),
                'error': 'misfire: scheduled run missed (grace time exceeded)'
            })
            if len(self._job_execution_history[event.job_id]) > 12:
                self._job_execution_history[event.job_id] = self._job_execution_history[event.job_id][:12]

        if event.exception or event.code == EVENT_JOB_EXECUTED:
            import datetime
            execution_time = datetime.datetime.now(datetime.timezone.utc)
            error_msg = str(event.exception) if event.exception else None
            
            # 初始化执行历史记录
            if event.job_id not in self._job_execution_history:
                self._job_execution_history[event.job_id] = []
            
            # 添加新的执行记录
            self._job_execution_history[event.job_id].insert(0, {
                'time': execution_time,
                'error': error_msg
            })
            
            # 保留最近12条记录
            if len(self._job_execution_history[event.job_id]) > 12:
                self._job_execution_history[event.job_id] = self._job_execution_history[event.job_id][:12]
            
            # 更新最后错误信息
            self._job_errors[event.job_id] = error_msg
            
            if event.exception:
                # 超时中止的任务以 asyncio.TimeoutError 形式进入 EVENT_JOB_ERROR，
                # 单独计入 timeout_count，不重复计入 error_count
                if isinstance(event.exception, asyncio.TimeoutError):
                    self._timeout_count += 1
                else:
                    self._error_count += 1
                logger.fail("任务执行异常", event.job_id, error_msg)
                logger.info(f"任务 {event.job_id} 的执行记录已添加到历史，错误信息: {error_msg}")
            else:
                logger.success("任务执行完成", event.job_id, "")
                logger.info(f"任务 {event.job_id} 的执行记录已添加到历史，执行成功")

            # 同步状态到Redis，供其他worker读取（放到线程池，避免同步Redis调用阻塞事件循环）
            self._sync_to_redis_offloop()
        elif event.code == EVENT_JOB_MISSED:
            self._misfire_count += 1
            logger.warning_msg("任务错过执行", event.job_id, "")
    
    def _get_redis_client(self):
        """获取Redis客户端"""
        if self._redis_client is None:
            try:
                from apps.common.utils.redis_pool_manager import get_redis_client
                self._redis_client = get_redis_client()
            except Exception as e:
                logger.warning_msg("Redis客户端获取失败", "", str(e))
        return self._redis_client

    def _sync_to_redis_offloop(self):
        """在事件循环线程构建状态快照，仅将Redis I/O放入线程池

        快照必须在事件循环线程构建：get_jobs_info 会读取 APScheduler 的
        MemoryJobStore 内部状态，跨线程读取可能与调度器修改 job 产生竞态。
        Redis 不可达时同步调用最长阻塞10~20秒，故只把写Redis的部分放线程池。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 不在事件循环内（如线程池执行器中调用），直接执行
            self._sync_to_redis()
            return

        # 上次同步未完成时跳过，避免高频执行事件堆积线程池任务，后台30秒循环兜底
        if self._sync_pending:
            return
        try:
            status = self._build_status_snapshot()
        except Exception as e:
            logger.warning_msg("构建调度器状态快照失败", "", str(e))
            return

        self._sync_pending = True
        future = loop.run_in_executor(None, self._write_status_to_redis, status)
        future.add_done_callback(self._clear_sync_pending)

    def _clear_sync_pending(self, _future):
        self._sync_pending = False

    def _build_status_snapshot(self) -> Dict:
        """构建调度器状态快照，转换 datetime 但不修改内部共享状态"""
        jobs_info = self.get_jobs_info()
        for job in jobs_info:
            # 转换datetime对象为ISO字符串
            if job.get('next_run_time'):
                job['next_run_time'] = job['next_run_time'].isoformat() if hasattr(job['next_run_time'], 'isoformat') else str(job['next_run_time'])
            if job.get('last_run_time'):
                job['last_run_time'] = job['last_run_time'].isoformat() if hasattr(job['last_run_time'], 'isoformat') else str(job['last_run_time'])
            # 在副本上转换执行历史，避免把 _job_execution_history 中的 datetime 就地改成字符串
            history = []
            for record in job.get('execution_history', []):
                item = dict(record)
                if item.get('time'):
                    item['time'] = item['time'].isoformat() if hasattr(item['time'], 'isoformat') else str(item['time'])
                history.append(item)
            job['execution_history'] = history

        return {
            'initialized': self._initialized,
            'running': self.scheduler.running if self.scheduler else False,
            'job_count': len(self.scheduler.get_jobs()) if self.scheduler else 0,
            'misfire_count': self._misfire_count,
            'timeout_count': self._timeout_count,
            'error_count': self._error_count,
            'timestamp': time.time(),
            'jobs': jobs_info,
            'scheduler_stats': self._scheduler_stats_snapshot(),
        }

    def _write_status_to_redis(self, status: Dict):
        """将状态快照写入Redis（纯I/O，可在线程池执行）"""
        try:
            redis_client = self._get_redis_client()
            if not redis_client:
                return
            redis_client.setex(
                SCHEDULER_STATUS_REDIS_KEY,
                SCHEDULER_STATUS_EXPIRE,
                json.dumps(status)
            )
        except Exception as e:
            logger.warning_msg("调度器状态同步到Redis失败", "", str(e))

    def _sync_to_redis(self):
        """同步构建快照并写入Redis（仅用于非事件循环线程）"""
        self._write_status_to_redis(self._build_status_snapshot())
    
    def _load_from_redis(self) -> Optional[Dict]:
        """从Redis加载调度器状态"""
        try:
            redis_client = self._get_redis_client()
            if not redis_client:
                return None
            
            status_json = redis_client.get(SCHEDULER_STATUS_REDIS_KEY)
            if status_json:
                status = json.loads(status_json)
                # 检查是否过期
                if time.time() - status.get('timestamp', 0) < SCHEDULER_STATUS_EXPIRE:
                    return status
        except Exception as e:
            logger.warning_msg("从Redis加载调度器状态失败", "", str(e))
        return None
    
    async def _background_sync_loop(self):
        """后台同步协程，每30秒静默同步一次状态到Redis"""
        self._sync_running = True
        logger.info("调度器状态后台同步任务已启动（每30秒）")
        
        while self._sync_running:
            try:
                # 在事件循环线程构建快照，仅Redis I/O放线程池
                status = self._build_status_snapshot()
                await asyncio.to_thread(self._write_status_to_redis, status)
                # 等待30秒
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                logger.info("调度器状态后台同步任务已取消")
                break
            except Exception as e:
                logger.warning_msg("后台同步任务异常", "", str(e))
                await asyncio.sleep(5)  # 异常后5秒重试
    
    def start(self) -> bool:
        if not self._initialized:
            logger.fail("调度器启动", f"{self.scheduler}", "未初始化")
            return False
            
        try:
            if self.scheduler and not self.scheduler.running:
                # 事件监听器已在init_scheduler中注册
                
                self.scheduler.start()
                logger.success("调度器", f"{self.scheduler}",  "已启动")
                
                # 启动后台同步协程（静默运行，不显示在任务列表中）
                if self.main_loop and not self._sync_task:
                    self._sync_task = asyncio.create_task(self._background_sync_loop())
                
                # 立即同步一次（仅快照在事件循环线程构建，Redis写入放线程池）
                self._sync_to_redis_offloop()
                
                return True
            else:
                logger.success("调度器", f"{self.scheduler}", "已在运行中")
                return True
        except Exception as e:
            logger.fail("调度器启动", f"{self.scheduler}", str(e))
            return False
    
    def shutdown(self):
        # 停止后台同步任务
        if self._sync_task:
            self._sync_running = False
            self._sync_task.cancel()
            try:
                asyncio.get_event_loop().run_until_complete(self._sync_task)
            except:
                pass
            self._sync_task = None
            logger.info("后台同步任务已停止")
        
        # 关闭调度器
        try:
            if self.scheduler and self.scheduler.running:
                self.scheduler.shutdown(wait=True)
                logger.success("调度器", f"{self.scheduler}",  "已关闭")
        except Exception as e:
                logger.fail("调度器关闭", f"{self.scheduler}", str(e))
    
    def get_jobs_info(self) -> List[Dict]:
        """获取所有任务信息"""
        if not self.scheduler:
            return []
        
        jobs = []
        for job in self.scheduler.get_jobs():
            # 尝试获取下一次运行时间，处理不同版本的 API
            next_run_time = None
            try:
                # 尝试使用 next_run_time 属性
                next_run_time = job.next_run_time
            except AttributeError:
                try:
                    # 尝试使用 _get_run_times 方法
                    run_times = job._get_run_times(None)
                    if run_times:
                        next_run_time = run_times[0]
                except Exception:
                    pass
            
            # 获取执行历史记录
            execution_history = self._job_execution_history.get(job.id, [])
            
            # 获取最后一次执行时间和错误信息
            last_run_time = execution_history[0]['time'] if execution_history else None
            last_error = execution_history[0]['error'] if execution_history else None
            
            # 获取任务描述信息
            description = self._job_descriptions.get(job.id)
            
            # 打印调试信息
            # logger.debug(f"任务 {job.id} 的信息: last_run_time={last_run_time}, last_error={last_error}, execution_history_length={len(execution_history)}, description={description}")
            
            jobs.append({
                'id': job.id,
                'name': job.name,
                'description': description,
                'next_run_time': next_run_time,
                'last_run_time': last_run_time,
                'last_error': last_error,  # 包含错误信息
                'execution_history': execution_history,  # 包含执行历史记录
                'trigger': str(job.trigger),
                'allow_manual_trigger': self._job_allow_manual.get(job.id, True),
                # 任务级别后端判定：job_id 形如 project_files.<租户目录>.<模块>_<函数名>，
                # 以 project_files. 前缀区分项目级/系统级，避免前端依赖 environment 缓存导致漂移
                'is_project_job': (job.id or '').startswith('project_files.'),
                # 真实执行状态：SUBMITTED~EXECUTED/ERROR 之间为 true（不依赖 next_run_time 推测）
                'is_running': job.id in self._running_job_ids
            })
        
        # 打印返回的任务列表
        # logger.debug(f"返回的任务列表: {jobs}")
        return jobs

# 全局调度器实例
scheduler_manager = SchedulerManager()

# ============================================================================
# 装饰器定义
# ============================================================================

def cron_task(**trigger_args):
    """Cron类型的定时任务装饰器"""
    def decorator(func):
        return task_registry.register(func, 'cron', **trigger_args)
    return decorator

def interval_task(**trigger_args):
    """间隔执行任务装饰器"""
    def decorator(func):
        return task_registry.register(func, 'interval', **trigger_args)
    return decorator

def date_task(**trigger_args):
    """指定日期执行任务装饰器"""
    def decorator(func):
        return task_registry.register(func, 'date', **trigger_args)
    return decorator

# 常用快捷装饰器
def daily_task(hour: int = 0, minute: int = 0):
    """每日定时任务快捷装饰器"""
    return cron_task(hour=hour, minute=minute)

def hourly_task(minute: int = 0):
    """每小时定时任务快捷装饰器"""
    return cron_task(minute=minute)

def weekly_task(day_of_week: str = 'mon', hour: int = 0, minute: int = 0):
    """每周定时任务快捷装饰器"""
    return cron_task(day_of_week=day_of_week, hour=hour, minute=minute)

# ============================================================================
# 初始化函数
# ============================================================================

def initialize_scheduler():
    """初始化并启动调度器"""
    if scheduler_manager.init_scheduler():
        scheduler_manager.start()
        atexit.register(scheduler_manager.shutdown)
        logger.info("✅ 定时任务系统启动完成")
    else:
        logger.error("🚫 定时任务系统启动失败")


def get_scheduler_status() -> Dict:
    """获取调度器状态（优先从Redis读取，支持跨worker访问）"""
    # 尝试从Redis读取（其他worker可能已写入）
    redis_status = scheduler_manager._load_from_redis()
    if redis_status:
        return redis_status
    
    # Redis中没有或过期，从本地读取
    local_status = {
        'initialized': scheduler_manager._initialized,
        'running': scheduler_manager.scheduler.running if scheduler_manager.scheduler else False,
        'job_count': len(scheduler_manager.scheduler.get_jobs()) if scheduler_manager.scheduler else 0,
        'misfire_count': scheduler_manager._misfire_count,
        'timeout_count': scheduler_manager._timeout_count,
        'error_count': scheduler_manager._error_count,
        'jobs': scheduler_manager.get_jobs_info(),
        'scheduler_stats': scheduler_manager._scheduler_stats_snapshot(),
    }
    
    # 如果本地有调度器，异步同步到Redis（不阻塞事件循环）
    if local_status['initialized']:
        scheduler_manager._sync_to_redis_offloop()
    
    return local_status


if __name__ == "__main__":
    # 应用启动时自动初始化
    # initialize_scheduler()
    # 或者在模块导入后合适的时机调用

    # 在其他模块中使用装饰器：
    from apps.data_opt.utils.scheduler import daily_task, hourly_task, interval_task

    @daily_task(hour=9, minute=0)  # 每天9点执行
    def refresh_stock():
        """刷新库存数据"""
        print("执行库存刷新...")
        # 你的业务逻辑

    @hourly_task(minute=30)  # 每小时的30分执行
    def sync_inventory():
        """同步库存信息"""
        print("同步库存信息...")
        # 你的业务逻辑

    @interval_task(hours=2)  # 每2小时执行一次
    def cleanup_temp_data():
        """清理临时数据"""
        print("清理临时数据...")
        # 你的业务逻辑

    # 使用完整的cron表达式
    from apps.data_opt.utils.scheduler import cron_task

    @cron_task(hour='9,11,13,15,17', minute=0, day_of_week='mon-fri')
    def complex_stock_task():
        """复杂定时任务：工作日的9,11,13,15,17点执行"""
        print("执行复杂库存任务...")