"""
全链路追踪（Trace ID）上下文模块

用 contextvars 贯穿「外部事件（HTTP 入站）」与「内部事件（cron_task / binlog）」两类链路，
使同一链路的入站请求、出站外呼、业务日志通过同一个 trace_id 在 SQLite 监控库中可串联查询。

设计要点（两头原则）：
- 第一头「界定链路」：只在 3 个框架入口打戳（入站中间件 / cron_task 装饰器 / binlog handler），
  业务代码零侵入。
- 第二头「消费链路」：出站外呼 wrapper、日志 DB handler 从 current_trace_id() 读取并落库。

注意：contextvars 不跨线程/跨进程传播。
- logger 异步队列、binlog Redis 攒批等跨边界场景，必须在「入队/序列化时」把 current_trace_id()
  快照进消息体，消费端取出后 bind() 还原，不能依赖跨边界后的 contextvars。
"""

import contextvars
import secrets
from datetime import datetime
from typing import Optional

# 当前链路的 trace_id。default=None 表示当前上下文未归属任何链路。
_trace_id: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "trace_id", default=None
)


def new_trace_id() -> str:
    """生成新的链路 trace_id 并绑定到当前上下文。

    格式：yyyymmdd-xxxxxxxx（17 位短 ID，8 位日期 + 短横 + 8 位随机十六进制）。
    例：20261226-a3f9c2e1

    Returns:
        新生成的 trace_id
    """
    tid = f"{datetime.now():%Y%m%d}-{secrets.token_hex(4)}"
    _trace_id.set(tid)
    return tid


def current_trace_id() -> Optional[str]:
    """读取当前上下文的 trace_id（未归属时返回 None）。

    Returns:
        当前 trace_id 或 None
    """
    return _trace_id.get()


def bind(trace_id: Optional[str]) -> None:
    """把已有的 trace_id 绑定到当前上下文（用于消费端还原跨边界透传的链路）。

    Args:
        trace_id: 要绑定的 trace_id（None 表示清空上下文归属）
    """
    _trace_id.set(trace_id)


def clear() -> None:
    """清空当前上下文的 trace_id 归属。"""
    _trace_id.set(None)
