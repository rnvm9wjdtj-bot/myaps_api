#!/usr/bin/env python3
"""监控 clear → health → alerts 闭环强断言脚本（MyAPS 工作区技能配套）。

只依赖 Python 标准库，可直接用系统 python3 或项目 venv 执行：

    python3 .trae/skills/monitor-alert-loop-verify/scripts/verify_clear_health_alerts.py
    python3 verify_clear_health_alerts.py --base-url http://127.0.0.1:8001 --rounds 6

退出码：
    0  全部硬断言通过（环境无持续资源告警时，重建时序部分输出 SKIP，仍为 0）
    1  断言失败（闭环口径被破坏，例如汇总句进入铃铛、告警重复堆积）
    2  服务不可达或接口返回非预期结构（先完成服务重启/就绪轮询）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Tuple

SUMMARY_PATTERN = re.compile(r"^有 \d+ 个告警$")
# 数值抖动归一化：Swap使用率 (56.3%) 与 (53.0%) 视为同一告警类型
NUMERIC_PATTERN = re.compile(r"\d+(?:\.\d+)?%?")

RESOURCE_SOURCES = ("resource",)
BASIC_CHECK_KEYS = ("resource", "database", "scheduler", "redis")
NON_OVERALL_KEYS = ("http", "outbound_http")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="监控 clear → health → alerts 闭环验证")
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8001",
        help="监控服务根地址，默认 http://127.0.0.1:8001（也可用环境变量 MONITOR_BASE_URL）",
    )
    parser.add_argument("--rounds", type=int, default=6, help="等待资源防抖确认的轮数，默认 6")
    parser.add_argument(
        "--interval",
        type=float,
        default=6.2,
        help="轮询间隔秒数，默认 6.2（须大于 resource 缓存 TTL 5 秒）",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="单请求超时秒数")
    return parser.parse_args()


def normalize_type(message: str) -> str:
    """把百分比/小数数值归一为 #，用于跨采集轮次的同类型去重判断。"""
    return NUMERIC_PATTERN.sub("#", message or "")


class Client:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, method: str, path: str) -> Any:
        req = urllib.request.Request(
            self.base_url + path,
            data=b"" if method == "POST" else None,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{method} {path} HTTP {exc.code}: {body[:500]}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"{method} {path} 连接失败: {exc.reason}") from exc

    def health(self) -> Dict[str, Any]:
        return self.request("GET", "/monitor/api/health")

    def alerts(self) -> List[Dict[str, Any]]:
        payload = self.request("GET", "/monitor/api/alerts?limit=100")
        alerts = payload.get("alerts")
        if not isinstance(alerts, list):
            raise RuntimeError(f"/alerts 返回结构异常: {payload!r}")
        return alerts

    def clear(self) -> Dict[str, Any]:
        return self.request("POST", "/monitor/api/alerts/clear")


def resource_alerts(alerts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [a for a in alerts if a.get("source") in RESOURCE_SOURCES]


def assert_no_summary_messages(items: List[Dict[str, Any]], stage: str) -> None:
    summaries = [a for a in items if SUMMARY_PATTERN.match(a.get("message", ""))]
    if summaries:
        raise AssertionError(f"[{stage}] 汇总句被写入铃铛: {summaries!r}")


def alert_messages(items: List[Dict[str, Any]]) -> List[str]:
    return sorted(a.get("message", "") for a in items)


def main() -> int:
    args = parse_args()
    # 环境变量兜底（命令行显式传参优先级最高）
    import os

    base_url = args.base_url
    if "--base-url" not in sys.argv and os.environ.get("MONITOR_BASE_URL"):
        base_url = os.environ["MONITOR_BASE_URL"]

    client = Client(base_url, args.timeout)
    print(f"== 监控闭环验证: {base_url} ==")

    # 阶段 0：服务可达性 + health 结构口径
    try:
        health = client.health()
    except Exception as exc:  # noqa: BLE001 - 脚本顶层需要转成退出码 2
        print(f"BLOCKED: 健康接口不可用，请先完成重启与就绪轮询: {exc}")
        return 2

    checks = health.get("checks") or {}
    missing = [key for key in BASIC_CHECK_KEYS if key not in checks]
    if missing:
        print(f"FAIL: health.checks 缺少基础检查项 {missing}; checks={list(checks)}")
        return 1
    for key in NON_OVERALL_KEYS:
        if checks.get(key, {}).get("affects_overall") is not False:
            print(f"FAIL: checks.{key}.affects_overall 必须为 False（HTTP 不参与 overall 聚合）")
            return 1
    print(f"[0/6] health 结构 OK，overall={health.get('status')}，非聚合项={NON_OVERALL_KEYS}")

    # 阶段 1：clear 契约 —— 返回固定文案，且随后 GET alerts 立即为空
    clear_result = client.clear()
    if clear_result != {"message": "告警已清空"}:
        print(f"FAIL: clear 返回体不符合契约: {clear_result!r}")
        return 1
    alerts = client.alerts()
    if alerts:
        print(f"FAIL: clear 后 alerts 应立即为空，实际: {alerts!r}")
        return 1
    print("[1/6] clear 契约 OK：返回『告警已清空』，alerts 立即为空")

    # 阶段 2：clear 后立即 health（关键时序：resource 5 秒缓存可能命中）
    # 硬不变量：铃铛中任何 resource 告警都不能是“有 N 个告警”汇总句。
    health = client.health()
    immediate = resource_alerts(client.alerts())
    assert_no_summary_messages(immediate, "clear 后立即 health")
    print(f"[2/6] clear 后立即 health OK，resource 告警 {len(immediate)} 条，无汇总句")

    # 阶段 3：按缓存 TTL 推进真实采集，等待连续 3 次防抖确认出的具体告警
    confirmed: List[Dict[str, Any]] = []
    for round_no in range(1, args.rounds + 1):
        time.sleep(args.interval)
        health = client.health()
        current = resource_alerts(client.alerts())
        assert_no_summary_messages(current, f"防抖轮询第 {round_no} 轮")
        # 具体条目 = source 为 resource 且不是汇总句（阈值文案或资源检查失败文案）
        confirmed = [a for a in current if not SUMMARY_PATTERN.match(a.get("message", ""))]
        if confirmed:
            print(f"[3/6] 第 {round_no} 轮观察到已确认的具体 resource 告警 {len(confirmed)} 条")
            break
    else:
        print("[3/6] SKIP: 当前环境无持续 resource 告警，clear→缓存命中重建时序未被触发")
        print("PASS（通用硬断言部分；如需验证重建分支，请在资源越限环境运行）")
        return 0

    # 阶段 4：二次 clear 后立刻 health —— 本次缺陷的核心复现时序
    client.clear()
    health = client.health()
    rebuilt = resource_alerts(client.alerts())
    if not rebuilt:
        print("FAIL: 二次 clear 后立即 health 未重建已确认的 resource 告警")
        return 1
    assert_no_summary_messages(rebuilt, "二次 clear 后立即 health")
    specific = [
        a for a in rebuilt
        if "超过阈值" in a.get("message", "") or "检查失败" in a.get("message", "")
    ]
    if not specific:
        print(f"FAIL: 重建的 resource 告警缺少具体阈值/异常文案: {rebuilt!r}")
        return 1
    baseline_messages = alert_messages(rebuilt)
    print("[4/6] 二次 clear → 立即 health 重建 OK：")
    for msg in baseline_messages:
        print(f"       - {msg}")

    # 阶段 5：缓存命中窗口内连续重复 health，resource 告警集合必须稳定、不堆积
    for repeat in (1, 2):
        client.health()
        repeated = resource_alerts(client.alerts())
        assert_no_summary_messages(repeated, f"缓存命中重复 health 第 {repeat} 次")
        repeated_messages = alert_messages(repeated)
        if repeated_messages != baseline_messages:
            print("FAIL: 缓存命中重复 health 后 resource 告警集合发生变化")
            print(f"  before={baseline_messages!r}")
            print(f"  after ={repeated_messages!r}")
            return 1
    print("[5/6] 缓存命中内重复 health OK：告警集合稳定，无堆积")

    # 阶段 6：等待缓存过期后的真实采集 —— 同类型必须幂等替换，不能重复堆积
    time.sleep(args.interval)
    health = client.health()
    fresh = resource_alerts(client.alerts())
    if not fresh:
        print("FAIL: 缓存过期采集后已确认的 resource 告警消失（持续越限时不应消失）")
        return 1
    assert_no_summary_messages(fresh, "缓存过期真实采集后")
    type_keys = [normalize_type(a.get("message", "")) for a in fresh]
    duplicated = sorted({key for key in type_keys if type_keys.count(key) > 1})
    if duplicated:
        print(f"FAIL: 真实采集后同类型 resource 告警重复堆积: {duplicated}")
        print(json.dumps(fresh, ensure_ascii=False, indent=2))
        return 1

    checks = health.get("checks", {})
    print("[6/6] 缓存过期真实采集 OK：无汇总句、无同类型重复")
    print("PASS: live clear → health → alerts closed loop")
    print(f"overall={health.get('status')} message={health.get('message')}")
    print("resource_check=", json.dumps(checks.get("resource"), ensure_ascii=False))
    print("resource_alerts=", json.dumps(fresh, ensure_ascii=False, indent=2))
    print(
        "affects_overall=",
        {key: checks.get(key, {}).get("affects_overall") for key in NON_OVERALL_KEYS},
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL: {exc}")
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001 - 顶层统一出口，避免堆栈噪声
        print(f"ERROR: {exc}")
        sys.exit(2)
