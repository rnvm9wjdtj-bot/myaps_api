"""
监控模块数据模型

定义监控相关的 Pydantic 模型
"""

from typing import Dict, Any, List, Optional
from pydantic import BaseModel, Field
from datetime import datetime


class MemoryMetrics(BaseModel):
    """内存指标"""
    rss: float = Field(description="进程实际使用内存 (MB)")
    vms: float = Field(description="进程虚拟内存 (MB)")
    percent: float = Field(description="系统内存使用百分比")
    used: float = Field(description="系统已用内存 (MB)")
    total: float = Field(description="系统总内存 (MB)")


class CPUMetrics(BaseModel):
    """CPU 指标"""
    system: float = Field(description="系统 CPU 使用率 (%)")
    process: float = Field(description="进程 CPU 使用率 (%)")
    process_system_percent: float = Field(description="进程相对于系统的 CPU 使用率 (%)")
    count: int = Field(description="CPU 核心数")


class DiskMetrics(BaseModel):
    """磁盘指标"""
    percent: float = Field(description="磁盘空间使用率 (%)")
    used: float = Field(description="已用空间 (GB)")
    total: float = Field(description="总空间 (GB)")
    free: float = Field(description="剩余空间 (GB)")


class LoadMetrics(BaseModel):
    """系统负载指标"""
    load1: float = Field(description="1分钟平均负载")
    load5: float = Field(description="5分钟平均负载")
    load15: float = Field(description="15分钟平均负载")


class SwapMetrics(BaseModel):
    """Swap 指标"""
    percent: float = Field(description="Swap 使用率 (%)")
    used: float = Field(description="已用 Swap (MB)")
    total: float = Field(description="Swap 总量 (MB)")


class LoopLagMetrics(BaseModel):
    """事件循环阻塞指标"""
    last: float = Field(description="最近一次调度延迟 (秒)")
    max_60s: float = Field(description="60秒窗口内最大调度延迟 (秒)")
    avg_60s: float = Field(description="60秒窗口内平均调度延迟 (秒)")
    sample_count: int = Field(description="窗口内采样数")
    running: bool = Field(description="探针是否运行中")


class FdMetrics(BaseModel):
    """进程句柄/文件描述符指标（跨平台）"""
    current: int = Field(description="当前进程持有的 fd 数（Linux）或句柄数（Windows）")
    soft: Optional[int] = Field(None, description="RLIMIT_NOFILE 软限制（仅 Linux，可能为 None/无穷）")
    hard: Optional[int] = Field(None, description="RLIMIT_NOFILE 硬限制（仅 Linux，可能为 None/无穷）")
    percent: Optional[float] = Field(None, description="当前 fd / soft_limit 的百分比（仅 Linux；Windows 无上限为 None）")
    kind: str = Field('fd', description="指标类型：fd（Linux 文件描述符）/ handles（Windows 句柄）")


class DiskIOMetrics(BaseModel):
    """磁盘 I/O 吞吐指标（跨平台，Windows/Linux 通用）"""
    read_bps: float = Field(description="磁盘读取吞吐（字节/秒）")
    write_bps: float = Field(description="磁盘写入吞吐（字节/秒）")
    read_bytes: float = Field(description="累计读取字节数")
    write_bytes: float = Field(description="累计写入字节数")
    read_time_ms: float = Field(description="累计读取耗时（毫秒）")
    write_time_ms: float = Field(description="累计写入耗时（毫秒）")
    read_iops: float = Field(description="磁盘读 IOPS（次/秒）")
    write_iops: float = Field(description="磁盘写 IOPS（次/秒）")
    await_ms: float = Field(description="平均 I/O 延迟（毫秒）= (Δ读写耗时)/Δ操作数")
    util_percent: float = Field(description="磁盘利用率（%），近似 iostat %util，已 clamp 0~100")
    interval: float = Field(description="本次采样间隔（秒）")


class ResourceMetrics(BaseModel):
    """资源使用指标"""
    timestamp: float = Field(description="时间戳")
    memory: Optional[MemoryMetrics] = Field(None, description="内存指标")
    cpu: Optional[CPUMetrics] = Field(None, description="CPU 指标")
    disk: Optional[DiskMetrics] = Field(None, description="磁盘指标")
    load: Optional[LoadMetrics] = Field(None, description="系统负载指标")
    swap: Optional[SwapMetrics] = Field(None, description="Swap 指标")
    loop_lag: Optional[LoopLagMetrics] = Field(None, description="事件循环阻塞指标")
    fd: Optional[FdMetrics] = Field(None, description="进程文件描述符指标")
    disk_io: Optional[DiskIOMetrics] = Field(None, description="磁盘 I/O 吞吐指标")
    threads: int = Field(description="线程数")
    threads_peak: Optional[int] = Field(None, description="线程数峰值（自启动以来）")
    threads_delta: Optional[int] = Field(None, description="线程数相对上次采样的变化")
    threads_threshold: Optional[int] = Field(None, description="线程数告警阈值（前端进度条折算基数）")
    uptime: float = Field(description="运行时间 (秒)")
    error: Optional[str] = Field(None, description="错误信息")


class DBConnectionStatus(BaseModel):
    """数据库连接状态"""
    healthy: bool = Field(description="是否健康")
    last_check: Optional[float] = Field(None, description="最后检查时间")
    error: Optional[str] = Field(None, description="错误信息")


class DBConnectionSummary(BaseModel):
    """数据库连接汇总"""
    total: int = Field(description="总连接数")
    healthy: int = Field(description="健康连接数")
    unhealthy: int = Field(description="不健康连接数")


class DBMetrics(BaseModel):
    """数据库监控指标"""
    timestamp: float = Field(description="时间戳")
    connections: Dict[str, Any] = Field(description="数据库连接状态信息")
    pool: Dict[str, Any] = Field(description="连接池状态信息")


class JobExecutionRecord(BaseModel):
    """任务执行记录"""
    time: Optional[str] = Field(None, description="执行时间")
    error: Optional[str] = Field(None, description="错误信息")


class JobInfo(BaseModel):
    """定时任务信息"""
    id: str = Field(description="任务 ID")
    name: str = Field(description="任务名称")
    description: Optional[str] = Field(None, description="任务描述")
    trigger: str = Field(description="触发器")
    next_run_time: Optional[str] = Field(None, description="下次执行时间")
    last_run_time: Optional[str] = Field(None, description="上次执行时间")
    last_error: Optional[str] = Field(None, description="最后一次错误信息")
    execution_history: List[JobExecutionRecord] = Field(default_factory=list, description="执行历史记录")
    pending: bool = Field(description="是否等待执行")
    allow_manual_trigger: bool = Field(True, description="是否允许前端手动触发")
    is_project_job: bool = Field(False, description="是否为项目级任务（job_id 以 project_files. 前缀判定）")
    is_running: bool = Field(False, description="任务是否正在执行（SUBMITTED~EXECUTED/ERROR）")


class SchedulerStatus(BaseModel):
    """调度器状态"""
    timestamp: float = Field(description="时间戳")
    running: bool = Field(description="是否运行中")
    initialized: bool = Field(description="是否已初始化")
    error: Optional[str] = Field(None, description="错误信息")


class TaskExecutionStats(BaseModel):
    """定时任务执行统计（进程内累计）"""
    misfire_count: int = Field(description="错过执行（misfire）累计次数")
    timeout_count: int = Field(description="执行超时被强制中止累计次数")
    error_count: int = Field(description="执行异常累计次数")


class SchedulerExecStats(BaseModel):
    """定时任务执行耗时统计（进程内累计/窗口）"""
    execution_total: int = Field(0, description="执行总次数")
    avg_duration: float = Field(0.0, description="历史平均执行时长（秒）")
    avg_duration_window: float = Field(0.0, description="近期窗口平均执行时长（秒）")


class SchedulerMetrics(BaseModel):
    """定时任务监控指标"""
    timestamp: float = Field(description="时间戳")
    scheduler: SchedulerStatus = Field(description="调度器状态")
    jobs: List[JobInfo] = Field(description="任务列表")
    job_count: int = Field(description="任务数量")
    manual_trigger_enabled: bool = Field(False, description="是否允许前端手动触发（已配置 ADMIN_PASSWORD）")
    task_stats: Optional[TaskExecutionStats] = Field(None, description="执行统计")
    scheduler_stats: Optional[SchedulerExecStats] = Field(None, description="执行耗时统计（总次数/平均时长）")


class HealthStatus(BaseModel):
    """健康检查状态"""
    status: str = Field(description="整体状态: healthy/degraded/unhealthy")
    timestamp: float = Field(description="时间戳")
    checks: Dict[str, Any] = Field(description="各项检查结果")
    message: Optional[str] = Field(None, description="状态说明")


class AlertInfo(BaseModel):
    """告警信息"""
    level: str = Field(description="告警级别: info/warning/error/critical")
    message: str = Field(description="告警内容")
    timestamp: float = Field(description="告警时间")
    source: str = Field(description="告警来源")


class MonitorOverview(BaseModel):
    """监控总览"""
    timestamp: float = Field(description="时间戳")
    resource: ResourceMetrics = Field(description="资源指标")
    database: DBMetrics = Field(description="数据库指标")
    scheduler: SchedulerMetrics = Field(description="定时任务指标")
    alerts: List[AlertInfo] = Field(default_factory=list, description="当前告警")


class EventTypeStats(BaseModel):
    """单个事件类型的统计数据"""
    event_type: str = Field(description="事件类型标识")
    description: str = Field(description="事件描述")
    
    total_received: int = Field(0, description="总接收数")
    total_processed: int = Field(0, description="已处理数")
    total_failed: int = Field(0, description="失败数")
    pending_count: int = Field(0, description="待处理数")
    
    success_rate: float = Field(0.0, description="成功率 (%)")
    
    avg_processing_latency: float = Field(0.0, description="平均处理延迟 (ms)")
    
    last_activity_time: Optional[float] = Field(None, description="最后活动时间戳")
    first_received_time: Optional[float] = Field(None, description="首次接收时间戳")
    
    batch_size: int = Field(description="批量大小")
    flush_interval: float = Field(description="刷新间隔 (秒)")
    current_buffer_size: int = Field(0, description="当前缓冲区大小")
    
    events_last_minute: int = Field(0, description="最近1分钟事件数")
    events_last_hour: int = Field(0, description="最近1小时事件数")
    events_today: int = Field(0, description="今日事件数")


class EventMetrics(BaseModel):
    """事件监控指标"""
    timestamp: float = Field(description="时间戳")
    event_stats: Dict[str, EventTypeStats] = Field(default_factory=dict, description="各事件类型统计")
    summary: Dict[str, Any] = Field(default_factory=dict, description="汇总信息")


class PaginationMeta(BaseModel):
    """分页元数据"""
    page: int = Field(description="当前页码（从1开始）")
    page_size: int = Field(description="每页条数")
    total_count: int = Field(description="总记录数")
    total_pages: int = Field(description="总页数")
    has_next: bool = Field(description="是否有下一页")
    has_prev: bool = Field(description="是否有上一页")
    start_index: int = Field(description="当前页起始索引")
    end_index: int = Field(description="当前页结束索引")


class QueryResponse(BaseModel):
    """查询响应基类（包含分页）"""
    pagination: Optional[PaginationMeta] = Field(None, description="分页元数据")
    time_range: Optional[Dict[str, Any]] = Field(None, description="时间范围")
    filter_params: Optional[Dict[str, Any]] = Field(None, description="过滤条件")


class HistoryQueryResponse(QueryResponse):
    """历史查询响应"""
    http_requests: List[Dict[str, Any]] = Field(default_factory=list, description="接收请求列表")
    outbound_requests: List[Dict[str, Any]] = Field(default_factory=list, description="发送请求列表")
    logs: List[Dict[str, Any]] = Field(default_factory=list, description="系统日志列表")
