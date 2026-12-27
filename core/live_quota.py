"""通过官方 codex app-server --stdio 实时查询账号额度并写入 SQLite。"""
from __future__ import annotations

import logging
import signal
import json
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

from platform_compat import (
    IS_MACOS,
    IS_WINDOWS,
    PipeReader,
    build_command_argv,
    find_codex_binary,
    hidden_popen_kwargs,
    is_unlinked_or_multi_linked,
    open_lock_fd,
    pread_at,
    pwrite_at,
    touch_open_file,
    try_lock_fd,
    unlock_fd,
)

if not IS_WINDOWS:
    import selectors

# 活跃期后台轮询间隔（秒）
POLL_INTERVAL = 30.0
# 连续空闲超 ACTIVE_WINDOW 后的低频巡检间隔（秒）
IDLE_POLL_INTERVAL = 180.0
# 检测到 Codex 或 Skydive 活动后保持高频轮询的时间窗（秒）
ACTIVE_WINDOW = 600.0
# 实时额度同步的新鲜度有效期（秒），覆盖一次空闲巡检周期加余量
LIVE_FRESH_WINDOW = 240.0
# 服务端 resetsAt 动态计算的取整抖动容忍范围（秒）
RESET_JITTER_TOLERANCE = 4.0
# 同周期内因流式响应耗时导致的 resetsAt 最大漂移容忍上限（秒）
MAX_PERIOD_JITTER = 900.0
# 未指定时长槽位（windowDurationMins 为空）时的默认同周期抖动容忍（秒）
UNSPECIFIED_WINDOW_JITTER = 120.0
# 检测到 Skydive 或 Codex 活动后的防抖冷却时间（秒）
EVENT_COOLDOWN = 10.0
# 活跃期连续失败时的指数退避上限（秒）
ACTIVE_MAX_BACKOFF = 120.0
# 空闲期连续失败时的指数退避上限（秒）
MAX_BACKOFF = 300.0
# 触发服务端 429 限流时的温和退避下限（秒）
RATE_LIMIT_BACKOFF = 60.0
# 单次 app-server 查询的整体超时（秒）
RPC_TIMEOUT = 30.0
# 活跃期短保活会话的空闲自动回收时长（秒），空闲时回落为零常驻内存
SESSION_IDLE_TTL = 120.0
# 单条保活会话的最长存活时长（秒）与最大复用次数，定期自然轮换防资源累积
SESSION_MAX_AGE = 1800.0
SESSION_MAX_REQUESTS = 100
# 单次成功查询耗时达到该阈值时记录低噪慢查询日志（秒）
SLOW_SYNC_LOG_THRESHOLD = 5.0
# 检查 Skydive 本地活跃状态文件的心跳周期（秒）
WATCH_TICK = 2.0
# 判定系统刚从休眠唤醒的墙钟与单调时钟最小差值（秒），避开小幅 NTP 校时
WAKE_GAP_THRESHOLD = 15.0
# 休眠唤醒后给 Wi-Fi/路由重连预留的短暂缓冲时间（秒）
WAKE_SETTLE_DELAY = 5.0
# 服务端未提供 windowDurationMins (null) 时的固定槽位编码
SLOT_PRIMARY_UNSPECIFIED = -1
SLOT_SECONDARY_UNSPECIFIED = -2

# Skydive 本地任务库目录（仅 macOS 只读 stat 感知活跃度，不读取库内容）
SKYDIVE_TASKS_ROOT = Path.home() / "Library" / "Application Support" / "com.openai.sky.dive" / "Tasks"

def current_poll_interval(now_mono: float, last_activity_mono: float) -> float:
    """根据最近活动时间自适应选择高频（30s）或空闲低频（180s）轮询间隔。"""
    return POLL_INTERVAL if (now_mono - last_activity_mono) <= ACTIVE_WINDOW else IDLE_POLL_INTERVAL


def detect_system_wake(prev_wall: float, cur_wall: float,
                       prev_mono: float, cur_mono: float,
                       *, threshold: float = WAKE_GAP_THRESHOLD) -> bool:
    """通过墙钟与单调时钟增量差识别系统刚从休眠唤醒（忽略小幅 NTP 校时与时间回拨）。"""
    if prev_wall <= 0.0 or prev_mono <= 0.0:
        return False
    wall_dt = cur_wall - prev_wall
    mono_dt = cur_mono - prev_mono
    if wall_dt <= 0.0 or mono_dt < 0.0:
        return False
    return (wall_dt - mono_dt) >= threshold


def current_max_backoff(now_mono: float, last_activity_mono: float) -> float:
    """活跃期收敛退避上限以加快恢复，空闲期维持较长退避上限。"""
    return ACTIVE_MAX_BACKOFF if (now_mono - last_activity_mono) <= ACTIVE_WINDOW else MAX_BACKOFF


def failure_wait_delay(backoff: float, error: str | None, max_backoff: float) -> float:
    """计算本次失败后应等待的退避时长；429 限流采用更温和的起跳延迟。"""
    floor = RATE_LIMIT_BACKOFF if (error and "429" in error) else backoff
    return min(max_backoff, max(backoff, floor))


def next_failure_backoff(backoff: float, error: str | None, max_backoff: float) -> float:
    """计算下一次连续失败的退避基数，避免 429 场景过密重试。"""
    base = failure_wait_delay(backoff, error, max_backoff)
    if error and "429" in error:
        return min(max_backoff, max(RATE_LIMIT_BACKOFF, base * 2 if backoff >= RATE_LIMIT_BACKOFF else base))
    return min(max_backoff, base * 2)


def compute_next_due(now: float, last_done: float, last_activity: float,
                     current_next_due: float, *, urgent: bool) -> float:
    """按完成时刻计算下一次查询时间：常态守住 30s/180s 周期，仅在紧急补拉时走 10s 冷却。"""
    if last_done <= 0.0:
        return now
    scheduled = last_done + current_poll_interval(now, last_activity)
    if urgent:
        return min(scheduled, last_done + EVENT_COOLDOWN)
    if current_next_due <= 0.0:
        return scheduled
    return min(current_next_due, scheduled)


def period_jitter_tolerance(window_minutes: int | None) -> float:
    """按窗口时长计算同周期 resetsAt 漂移容差，吸收流式耗时偏移而不混淆跨周期。"""
    if window_minutes is None or window_minutes <= 0:
        return UNSPECIFIED_WINDOW_JITTER
    period = window_minutes * 60.0
    quarter = period / 4.0
    if quarter < RESET_JITTER_TOLERANCE:
        return quarter
    return min(MAX_PERIOD_JITTER, quarter)


def format_window_label(minutes: int) -> str:
    """将窗口分钟数或未指定时长槽位编码格式化为可读标签。"""
    if minutes == SLOT_PRIMARY_UNSPECIFIED:
        return "主窗口"
    if minutes == SLOT_SECONDARY_UNSPECIFIED:
        return "副窗口"
    return f"{minutes}m"


def resets_match(a: float | None, b: float | None) -> bool:
    """判断两个重置时间戳是否表示同一周期（忽略服务端 ±1~4 秒取整抖动）。"""
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= RESET_JITTER_TOLERANCE


# 表的唯一键使用窗口槽位，时长仅为属性，不能用于区分主副窗口。
_BUCKETS = """
CREATE TABLE IF NOT EXISTS rate_limits_buckets (
    limit_id TEXT NOT NULL, slot TEXT NOT NULL CHECK(slot IN ('primary','secondary','meta')),
    window_minutes INTEGER NOT NULL, limit_name TEXT, remaining_percent INTEGER, used_percent REAL,
    resets_at REAL, plan_type TEXT, credits TEXT, ordinary_usage_allowed INTEGER,
    rate_limit_reached_type TEXT, spend_control_reached INTEGER, individual_limit_reached INTEGER,
    source TEXT NOT NULL, observed_at REAL NOT NULL, confirmed_at REAL,
    PRIMARY KEY(limit_id,slot)
)"""
_LATEST = """
CREATE TABLE IF NOT EXISTS rate_limits_latest (
    window_minutes INTEGER NOT NULL, remaining_percent INTEGER, used_percent REAL,
    resets_at REAL, plan_type TEXT, credits TEXT, observed_at REAL NOT NULL,
    limit_id TEXT NOT NULL, slot TEXT PRIMARY KEY NOT NULL, source TEXT NOT NULL, confirmed_at REAL
)"""
_STATE = """
CREATE TABLE IF NOT EXISTS quota_sync_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), last_attempt_at REAL, last_success_at REAL,
    last_source TEXT, ordinary_usage_allowed INTEGER, last_error TEXT,
    backoff_until REAL, retry_at REAL
)"""
_COLUMNS = ("limit_id", "slot", "window_minutes", "limit_name", "remaining_percent", "used_percent",
            "resets_at", "plan_type", "credits", "ordinary_usage_allowed", "rate_limit_reached_type",
            "spend_control_reached", "individual_limit_reached", "source", "observed_at", "confirmed_at")
_PUT = ("INSERT OR REPLACE INTO rate_limits_buckets (" + ",".join(_COLUMNS)
        + ") VALUES (" + ",".join(":" + k for k in _COLUMNS) + ")")
_PROJECT = """
INSERT INTO rate_limits_latest(window_minutes,remaining_percent,used_percent,resets_at,
    plan_type,credits,observed_at,limit_id,slot,source,confirmed_at)
SELECT window_minutes,remaining_percent,used_percent,resets_at,plan_type,credits,observed_at,
    limit_id,slot,source,confirmed_at FROM rate_limits_buckets WHERE limit_id='codex'"""
_PLAN_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
_LIMIT_ID_RE = re.compile(r"[A-Za-z0-9._:/-]{1,80}")
_BALANCE_RE = re.compile(r"[-+]?\d{1,24}(?:\.\d{1,16})?")
_PRIVATE = re.compile(r"(?i)account[_ -]?id|bearer|(?:api[_ -]?key|token|password|secret)|"
                      r"sk-[A-Za-z0-9_-]{10,}|gh[pousr]_|github_pat_|eyJ[\w-]{8,}\.|AKIA[A-Z0-9]{16}")
_REASONS = {
    "rate_limit_reached": "额度已用尽",
    "workspace_owner_credits_depleted": "工作区所有者余额不足",
    "workspace_member_credits_depleted": "工作区成员余额不足",
    "workspace_owner_usage_limit_reached": "工作区所有者已达使用上限",
    "workspace_member_usage_limit_reached": "工作区成员已达使用上限",
}


class QuotaError(RuntimeError):
    """只接受程序内部固定提示，不接收后端正文。"""


class RpcTimeoutError(QuotaError, TimeoutError):
    """区分握手超时与接口响应超时，同时兼容捕获 TimeoutError 的调用方。"""


class LockTimeoutError(TimeoutError):
    """区分本地文件锁等待超时，同时兼容 metrics_daemon 对 TimeoutError 的捕获。"""


def safe_error(exc: BaseException) -> str:
    """所有错误出口仅使用本地分类，不拼接原始响应、路径或异常参数。"""
    if isinstance(exc, QuotaError):
        message = " ".join(str(exc).split())
        if re.fullmatch(r"[\u4e00-\u9fff，。；、（）0-9 ]{1,96}", message):
            return message
    if isinstance(exc, LockTimeoutError):
        return "等待文件锁超时"
    if isinstance(exc, TimeoutError):
        return "额度查询超时"
    if isinstance(exc, sqlite3.Error):
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return "统计库正忙，请稍后重试"
        return "统计库读写失败"
    if isinstance(exc, (ValueError, TypeError, OverflowError, RecursionError)):
        return "额度数据格式异常"
    if isinstance(exc, OSError):
        return "额度服务或本地文件暂不可用"
    return "额度查询失败"


def _require(valid):
    if not valid:
        raise ValueError("额度数据格式异常")


def _number(value, low, high, *, integral=False):
    # 先比较整数边界，再做浮点转换，避免超大整数引发溢出。
    _require(type(value) is int or (not integral and type(value) is float))
    _require(low <= value <= high)
    return value


def _text(value, length=80):
    if value is None:
        return None
    _require(isinstance(value, str) and len(value) <= 1024)
    value.encode("utf-8")
    _require(not _PRIVATE.search(value) and not any(ord(c) < 32 for c in value))
    return " ".join(value.split())[:length] or None


def _ident(value):
    _require(isinstance(value, str) and _LIMIT_ID_RE.fullmatch(value) and not _PRIVATE.search(value))
    return "codex" if value.lower() == "codex" else value


def _boolean(value):
    _require(value is None or type(value) is bool)
    return None if value is None else int(value)


def _credits(value):
    if value is None:
        return None
    _require(isinstance(value, dict))
    raw = {}
    for key, alt in (("has_credits", "hasCredits"), ("unlimited", "unlimited")):
        if key in value or alt in value:
            v = value.get(key, value.get(alt))
            _boolean(v)
            raw[key] = v
    if "balance" in value:
        amount = value["balance"]
        if type(amount) in (float, int):
            amount = _number(amount, -10**24, 10**24)
        elif amount is not None:
            _require(isinstance(amount, str))
            if not _BALANCE_RE.fullmatch(amount):
                # 官方允许非数字字符串，无法计量时不保存原文。
                _text(amount)
                amount = None
        raw["balance"] = amount
    return json.dumps(raw, separators=(",", ":"))


def _individual(value):
    if value is None:
        return None
    _require(isinstance(value, dict))
    cap, used = value.get("limit"), value.get("used")
    _require(isinstance(cap, str) and isinstance(used, str) and _BALANCE_RE.fullmatch(used))
    _number(value.get("resetsAt", value.get("resets_at")), 0, 253402300799, integral=True)
    remaining = _number(value.get("remainingPercent", value.get("remaining_percent")),
                        -2147483648, 2147483647, integral=True)
    if cap == "unlimited":
        return 0
    _require(_BALANCE_RE.fullmatch(cap))
    return int(remaining <= 0 or Decimal(used) >= Decimal(cap))


def _extract_windows(snap, *, live=True):
    result = {}
    for slot, missing in (("primary", -1), ("secondary", -2)):
        window = snap.get(slot)
        if window is None:
            continue
        _require(isinstance(window, dict))
        duration = window.get("windowDurationMins" if live else "window_minutes")
        minutes = missing if duration is None else _number(duration, 1, 10_000_000, integral=True)
        used = _number(window.get("usedPercent" if live else "used_percent"), 0, 2147483647, integral=live)
        reset = window.get("resetsAt" if live else "resets_at")
        if reset is not None:
            _number(reset, 1, 253402300799, integral=live)
        result[slot] = dict(window_minutes=minutes, remaining_percent=max(0, round(100-used)),
                            used_percent=used, resets_at=reset)
    return result


def _bucket(key, snap, *, live, ordinary=None):
    _require(isinstance(snap, dict))
    ident = _ident(key)
    def field(camel, snake):
        return snap.get(camel if live else snake)
    given = field("limitId", "limit_id")
    _require(given is None or _ident(given) == ident)
    plan = field("planType", "plan_type")
    _require(plan is None or (isinstance(plan, str) and _PLAN_RE.fullmatch(plan) and not _PRIVATE.search(plan)))
    reached = field("rateLimitReachedType", "rate_limit_reached_type")
    _require(reached is None or (isinstance(reached, str) and reached in _REASONS))
    return dict(limit_id=ident, limit_name=_text(field("limitName", "limit_name"), 64),
                plan_type=plan, credits=_credits(snap.get("credits")), ordinary_usage_allowed=ordinary,
                rate_limit_reached_type=reached,
                spend_control_reached=_boolean(field("spendControlReached", "spend_control_reached")),
                individual_limit_reached=_individual(field("individualLimit", "individual_limit")),
                windows=_extract_windows(snap, live=live))


def _extract_buckets(result):
    _require(isinstance(result, dict) and isinstance(result.get("rateLimits"), dict))
    ordinary = _boolean(result.get("ordinaryUsageAllowed"))
    single = result["rateLimits"]
    data = result.get("rateLimitsByLimitId")
    _require(data is None or (isinstance(data, dict) and len(data) <= 1024))
    buckets = {}
    for key, snap in (data or {}).items():
        try:
            ident = _ident(key)
            _require(ident not in buckets)
            if ident == "codex" and isinstance(snap, dict) and single.get("limitId") in (None, "codex"):
                # 多桶视图中省略的权限字段可由本次主视图补齐，显式空值仍为未知。
                snap = {**{k: single[k] for k in ("rateLimitReachedType", "spendControlReached",
                                                   "individualLimit") if k in single}, **snap}
            buckets[ident] = _bucket(ident, snap, live=True, ordinary=ordinary)
        except ValueError:
            # 错误的主桶不能当成“已清空”提交，非法附加桶不能降级成主桶。
            if isinstance(key, str) and key.lower() == "codex":
                raise
    single_id = single.get("limitId")
    ident = _ident("codex" if single_id is None else single_id)
    fallback = _bucket(ident, single, live=True, ordinary=ordinary)
    if ident not in buckets and (ident == "codex" or not data):
        buckets[ident] = fallback
    _require(buckets)
    return list(buckets.values())


def _rows(db):
    cur = db.execute("SELECT " + ",".join(_COLUMNS) + " FROM rate_limits_buckets")
    return {(row[0], row[1]): dict(zip(_COLUMNS, row)) for row in cur}


def _source(rows):
    sources = {r["source"] for r in rows.values()}
    return "mixed" if len(sources) > 1 else next(iter(sources), None)


def _project(db):
    db.execute("DELETE FROM rate_limits_latest")
    db.execute(_PROJECT)


def setup(db):
    """仅迁移额度表，旧版无槽位时按已有窗口顺序保留快照，等待官方重新确认。"""
    def columns(table):
        return {r[1] for r in db.execute("PRAGMA table_info(" + table + ")")}
    if ("slot" in columns("rate_limits_buckets") and "slot" in columns("rate_limits_latest")
            and "retry_at" in columns("quota_sync_state")):
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(_STATE)
        for name in ("backoff_until", "retry_at"):
            if name not in columns("quota_sync_state"):
                db.execute("ALTER TABLE quota_sync_state ADD COLUMN " + name + " REAL")
        legacy = columns("rate_limits_buckets")
        if legacy and "slot" not in legacy:
            db.execute("ALTER TABLE rate_limits_buckets RENAME TO quota_previous")
        db.execute(_BUCKETS)
        if legacy and "slot" not in legacy:
            db.execute("""
                INSERT INTO rate_limits_buckets(limit_id,slot,window_minutes,limit_name,remaining_percent,
                    used_percent,resets_at,plan_type,credits,ordinary_usage_allowed,rate_limit_reached_type,
                    source,observed_at,confirmed_at)
                SELECT limit_id,CASE WHEN window_minutes=0 THEN 'meta' WHEN n=1 THEN 'primary' ELSE 'secondary' END,
                    window_minutes,limit_name,remaining_percent,used_percent,resets_at,plan_type,credits,
                    ordinary_usage_allowed,rate_limit_reached_type,source,observed_at,NULL
                FROM (SELECT *,row_number() OVER(PARTITION BY limit_id ORDER BY observed_at DESC,
                    CASE window_minutes WHEN -1 THEN 0 WHEN -2 THEN 10000001 ELSE window_minutes END) AS n
                    FROM quota_previous) WHERE n<=2""")
            db.execute("DROP TABLE quota_previous")
        if "slot" not in columns("rate_limits_latest"):
            if not _rows(db) and columns("rate_limits_latest"):
                db.execute("""INSERT INTO rate_limits_buckets(limit_id,slot,window_minutes,remaining_percent,
                    used_percent,resets_at,plan_type,credits,source,observed_at)
                    SELECT 'codex',CASE WHEN window_minutes=0 THEN 'meta'
                        WHEN row_number() OVER(ORDER BY window_minutes)=1 THEN 'primary' ELSE 'secondary' END,
                        window_minutes,remaining_percent,used_percent,resets_at,plan_type,credits,'rollout',observed_at
                    FROM rate_limits_latest WHERE lower(coalesce(limit_id,'codex'))='codex'""")
            db.execute("DROP TABLE IF EXISTS rate_limits_latest")
        db.execute(_LATEST)
        _project(db)
        db.execute("""INSERT INTO quota_sync_state(singleton,last_source) VALUES(1,?)
            ON CONFLICT(singleton) DO UPDATE SET last_source=excluded.last_source,
            last_error=CASE WHEN last_error IS NOT NULL THEN '上次额度查询失败' END""", (_source(_rows(db)),))


def _material(old, new):
    """续期和秒级校时要落库，但无需每次通知前台。"""
    return (any(old[k] != new[k] for k in _COLUMNS if k not in ("confirmed_at", "observed_at", "resets_at"))
            or not resets_match(old["resets_at"], new["resets_at"]))


def _stamp(row):
    return max(row["observed_at"], row["confirmed_at"] or 0)


def _next_attempt(db, started):
    """在当前写事务中分配代次。观测、周期比较与退避仍使用真实时间。"""
    previous = db.execute("SELECT last_attempt_at FROM quota_sync_state WHERE singleton=1").fetchone()
    if not previous or previous[0] is None:
        return started
    old = previous[0]
    return max(started, old + 1e-6, math.nextafter(old, math.inf))


def _merge(db, buckets, ts, *, started_at=None):
    """调用方已持采集锁和事务。仅在这里裁决槽位，兼容表从最终主桶投影。"""
    live = started_at is not None
    before = _rows(db)
    current = dict(before)
    state = db.execute("""SELECT last_success_at,last_error,ordinary_usage_allowed
                          FROM quota_sync_state WHERE singleton=1""").fetchone()
    success, error, previous_allowed = state or (None, None, None)
    allowed = buckets[0]["ordinary_usage_allowed"] if live else previous_allowed
    retry = False
    changed = live and (bool(error) or success is None or allowed != previous_allowed)
    wall = max(ts, time.time()) if live else ts

    def in_flight(row):
        # 实时请求由额度锁串行化。回拨时上一代官方确认可能稍晚于本轮起点，
        # 只有不持额度锁的日志采集能在请求期间写入更新的观测。
        return live and row["source"] == "rollout" and started_at < _stamp(row) <= wall + 0.001

    def fresh(row):
        stamp = row["confirmed_at"]
        return (not error and row["source"] == "live" and stamp is not None
                and 0 <= ts - stamp <= LIVE_FRESH_WINDOW)

    incoming = set()
    for bucket in buckets:
        ident = bucket["limit_id"]
        prior = {key: r for key, r in before.items() if key[0] == ident}
        windows = bucket["windows"]
        fields = {k: v for k, v in bucket.items() if k != "windows"}
        if not live:
            # 延迟补扫的日志不能让官方快照已清理的桶重新出现。
            if success is not None and ts <= success:
                continue
            fields["ordinary_usage_allowed"] = allowed
            if not windows:
                if any(fresh(r) or _stamp(r) >= ts for r in prior.values()):
                    continue
                for key in prior:
                    current.pop(key)
            if any(k[1] == "meta" and _stamp(r) >= ts for k, r in prior.items()):
                continue
        if not windows:
            windows = {"meta": dict(window_minutes=0, remaining_percent=None, used_percent=None, resets_at=None)}
        for slot, window in windows.items():
            key = (ident, slot)
            incoming.add(key)
            old = before.get(key)
            row = dict(fields, **window, slot=slot, source="live" if live else "rollout",
                       observed_at=ts, confirmed_at=ts if live else None)
            if old:
                a, b = old["resets_at"], row["resets_at"]
                same_span = old["window_minutes"] == row["window_minutes"]
                jitter = period_jitter_tolerance(row["window_minutes"])
                if in_flight(old):
                    # 仅当飞行期间写入的 rollout 确实领先于本次 live（如跨周期、窗口变化或用量更高）时
                    # 才保留 rollout 并安排补拉；同周期且 live 已追平或领先时直接确认，避免高频并发活锁。
                    same_period_rollout = (
                        slot != "meta" and same_span
                        and old["used_percent"] is not None and row["used_percent"] is not None
                        and (a is None or b is None or abs(a - b) <= jitter)
                    )
                    if not (same_period_rollout and row["used_percent"] >= old["used_percent"]):
                        retry = True
                        continue
                if not live and ts <= _stamp(old):
                    continue
                # 同一槽位拒绝周期倒灌；同周期内因流式响应耗时导致的漂移不视为跨周期。
                earlier = b is not None and a is not None and b < a - jitter
                expired = b is not None and b < ts - RESET_JITTER_TOLERANCE
                # 重置点两侧可能同时收到新旧周期。比较两个截止时间的跨度，
                # 不能只按旧截止时间距离当前时刻的秒数判定，两个端点均可能取整。
                period = row["window_minutes"] * 60
                previous_period = earlier and (
                    not live or b <= ts + jitter or
                    (period > 0 and a - b >= period - 2 * jitter)
                )
                if same_span and (previous_period or (a is None and expired)):
                    if live and ident == "codex":
                        # 旧主快照中的账号权限也可能过时，不能更新确认时间或覆盖新权限。
                        message = "收到旧周期额度，等待重新确认"
                        _write_error_in_transaction(db, started_at, message, None, ts + EVENT_COOLDOWN)
                        return error != message, True
                    if live:
                        retry = True
                    continue
                if not live:
                    for k in ("plan_type", "limit_name", "credits", "spend_control_reached",
                              "individual_limit_reached", "rate_limit_reached_type"):
                        if row[k] is None:
                            row[k] = old[k]
                    if slot != "meta" and same_span:
                        new_period = a is not None and b is not None and b > a + jitter
                        reset_zero = row["used_percent"] == 0 and (a is None or b is None or ts >= a - RESET_JITTER_TOLERANCE)
                        if not new_period and not reset_zero and row["used_percent"] < old["used_percent"]:
                            continue
                        if row["used_percent"] == old["used_percent"] and not new_period and fresh(old):
                            continue
                        # 同周期 rollout 的 resets_at 受流式响应耗时影响会向后漂移：
                        # 已有 live 基准时保留权威 resets_at，否则取较小值防止高水位棘轮。
                        if not new_period and a is not None and b is not None:
                            row["resets_at"] = a if old["source"] == "live" else min(a, b)
                        # 同周期同百分比且无实质字段变化时，跳过重复改写 rollout 的 observed_at，减少无效 WAL 写入。
                        if (not new_period and old["source"] == "rollout"
                                and row["used_percent"] == old["used_percent"]
                                and not _material(old, row)):
                            continue
                elif not _material(old, row) and _stamp(old) <= ts:
                    row["observed_at"] = old["observed_at"]
            if slot != "meta" and not live:
                current.pop((ident, "meta"), None)
            current[key] = row

    if live:
        # 以一次官方完整结果为边界清除残留桶，保留请求飞行期间更新的槽位。
        for key in before.keys() - incoming:
            if in_flight(before[key]):
                retry = True
            else:
                current.pop(key, None)
        for key in list(current):
            if key[1] == "meta" and any((key[0], slot) in current for slot in ("primary", "secondary")):
                current.pop(key)
            elif current[key]["ordinary_usage_allowed"] != allowed:
                current[key] = dict(current[key], ordinary_usage_allowed=allowed)

    dirty = set()
    for key in before.keys() - current.keys():
        db.execute("DELETE FROM rate_limits_buckets WHERE limit_id=? AND slot=?", key)
        dirty.add(key)
        changed = True
    for key, row in current.items():
        old = before.get(key)
        if old == row:
            continue
        dirty.add(key)
        if old is None or _material(old, row):
            changed = True
            db.execute(_PUT, row)
        else:
            db.execute("""UPDATE rate_limits_buckets SET confirmed_at=:confirmed_at, observed_at=:observed_at,
                        resets_at=:resets_at WHERE limit_id=:limit_id AND slot=:slot""", row)
    if any(k[0] == "codex" for k in dirty):
        if changed:
            _project(db)
        else:
            db.executemany("""UPDATE rate_limits_latest SET confirmed_at=:confirmed_at, observed_at=:observed_at,
                              resets_at=:resets_at WHERE slot=:slot""",
                           (current[key] for key in dirty if key[0] == "codex"))
    if live:
        db.execute("""UPDATE quota_sync_state SET last_attempt_at=?,last_success_at=?,last_source=?,
                    ordinary_usage_allowed=?,last_error=NULL,backoff_until=NULL,retry_at=? WHERE singleton=1""",
                   (_next_attempt(db, started_at), ts, _source(current), allowed, ts + EVENT_COOLDOWN if retry else None))
    elif dirty:
        db.execute("UPDATE quota_sync_state SET last_source=? WHERE singleton=1", (_source(current),))
    return bool(changed), retry


def record_rollout_buckets(db, value, ts):
    """异常的额度事件只回滚自身，底层数据库异常仍由文件事务报告。"""
    if not isinstance(value, dict) or not ("primary" in value or "secondary" in value):
        return
    # SAVEPOINT 不能成为最外层事务，否则 RELEASE 会提前提交文件采集进度。
    if not db.in_transaction:
        db.execute("BEGIN")
    db.execute("SAVEPOINT quota_event")
    try:
        _number(ts, 1, 253402300799)
        ident = value.get("limit_id")
        bucket = _bucket("codex" if ident is None else ident, value, live=False)
        _merge(db, [bucket], ts)
    except (ValueError, TypeError, OverflowError, RecursionError):
        db.execute("ROLLBACK TO quota_event")
    except BaseException:
        # 磁盘或连接故障可能已使 SQLite 自动回滚。
        if db.in_transaction:
            db.execute("ROLLBACK TO quota_event")
        raise
    finally:
        if db.in_transaction:
            db.execute("RELEASE quota_event")


def _persist_live(db, result, observed_at, *, started_at=None):
    """合并前在写锁内重新读库，检测飞行期间的更新。"""
    buckets = _extract_buckets(result)
    with db:
        db.execute("BEGIN IMMEDIATE")
        return _merge(db, buckets, observed_at, started_at=observed_at if started_at is None else started_at)


def _write_error_in_transaction(db, attempt_ts, message, backoff_until, retry_at):
    db.execute("""UPDATE quota_sync_state SET last_attempt_at=?,last_error=?,backoff_until=?,
                  retry_at=? WHERE singleton=1""", (_next_attempt(db, attempt_ts), message, backoff_until, retry_at))


def _write_error(db, attempt_ts, error_text, backoff_until=None):
    message = safe_error(QuotaError(error_text))
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT last_error FROM quota_sync_state WHERE singleton=1").fetchone()
        _write_error_in_transaction(db, attempt_ts, message, backoff_until, None)
    return not old or old[0] != message


# 单次会话的所有输入帧共用上限，含换行、通知与不完整帧。
RPC_INPUT_LIMIT = 8 * 1024 * 1024


def _classify_rpc_error(error_obj, expected: int) -> str:
    """将 JSON-RPC 错误映射为脱敏后的固定中文分类，绝不转发原始正文。"""
    if expected == 1:
        return "额度服务初始化失败"
    text = ""
    if isinstance(error_obj, dict):
        msg = error_obj.get("message")
        if isinstance(msg, str):
            text = msg.lower()
    if re.search(r"\b429\b", text) or "too many requests" in text:
        return "额度接口触发限流（429）"
    if re.search(r"\b401\b", text) or "unauthorized" in text or "unauthenticated" in text:
        return "额度接口鉴权失败（401）"
    if re.search(r"\b403\b", text) or "forbidden" in text:
        return "额度接口权限受限（403）"
    for code in ("500", "502", "503", "504"):
        if re.search(rf"\b{code}\b", text):
            return f"额度接口服务端异常（{code}）"
    if "timed out" in text or "timeout" in text:
        return "额度接口请求超时"
    if any(k in text for k in (
        "error sending request", "dns", "connection", "connect", "network",
        "proxy", "tls", "ssl", "reset by peer",
    )):
        return "额度接口网络连接失败"
    return "额度接口查询失败"


def _rpc_frame(**fields) -> bytes:
    """序列化单行 JSON-RPC 2.0 请求帧。"""
    return (json.dumps({"jsonrpc": "2.0", **fields}, separators=(",", ":")) + "\n").encode()


def _consume_rpc_frames(buf: bytearray, expected_id: int, has_pending_write: bool,
                        remaining_fn, *, is_init: bool = False) -> dict | None:
    """按换行符逐帧解析 buf 中的 JSON-RPC 响应，忽略无 id 异步通知，命中目标 id 返回 result。"""
    while b"\n" in buf:
        remaining_fn()
        idx = buf.index(b"\n")
        line = bytes(buf[:idx])
        del buf[:idx + 1]
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(msg, dict) or "id" not in msg:
            continue
        if (has_pending_write or "method" in msg or msg.get("jsonrpc", "2.0") != "2.0"
                or type(msg["id"]) is not int or msg["id"] != expected_id):
            raise QuotaError("额度服务响应顺序异常")
        # 不持久化或转发后端错误正文，只对外报告固定分类。
        if "error" in msg:
            raise QuotaError(_classify_rpc_error(msg["error"], 1 if is_init else 2))
        result = msg.get("result")
        if not isinstance(result, dict):
            raise QuotaError("额度服务响应格式异常")
        remaining_fn()
        return result
    return None


def _rpc_roundtrip(proc, buf: bytearray, pending: bytes, expected_id: int,
                   deadline: float, stop_event, *, is_init: bool = False,
                   reader: PipeReader | None = None) -> dict:
    """在统一截止时间内发送单条 JSON-RPC 请求并读取匹配 id 的响应，忽略异步通知。"""
    def remaining():
        if stop_event.is_set():
            raise QuotaError("实时额度查询已取消")
        left = deadline - time.monotonic()
        if left <= 0:
            raise RpcTimeoutError("额度服务启动超时" if is_init else "额度接口响应超时")
        return min(0.1, left)

    budget = RPC_INPUT_LIMIT
    if IS_WINDOWS:
        # Windows 匿名管道不支持 select，使用独立读线程队列确保同等非阻塞超时与逐帧切割行为。
        active_reader = reader if reader is not None else PipeReader(proc.stdout)
        # 若请求发出前管道中已有异常带 id 响应，保持与 POSIX 同等的乱序检测语义。
        has_pre, pre_chunk = active_reader.read_nowait()
        if has_pre:
            if pre_chunk is None:
                raise QuotaError("额度服务提前退出")
            budget -= len(pre_chunk)
            if budget < 0:
                raise QuotaError("额度响应超过大小限制")
            buf.extend(pre_chunk)
            _consume_rpc_frames(buf, expected_id, bool(pending), remaining, is_init=is_init)
        if pending:
            remaining()
            proc.stdin.write(pending)
            proc.stdin.flush()
            pending = b""
        while True:
            chunk = active_reader.read_chunk(remaining())
            remaining()
            if chunk is None:
                raise QuotaError("额度服务提前退出")
            if not chunk:
                continue
            budget -= len(chunk)
            if budget < 0:
                raise QuotaError("额度响应超过大小限制")
            buf.extend(chunk)
            result = _consume_rpc_frames(buf, expected_id, False, remaining, is_init=is_init)
            if result is not None:
                return result

    os.set_blocking(proc.stdin.fileno(), False)
    os.set_blocking(proc.stdout.fileno(), False)
    with selectors.DefaultSelector() as selector:
        if pending:
            selector.register(proc.stdin, selectors.EVENT_WRITE)
        selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            # 同一批事件先检查可读数据，拒绝在请求发出前已送达的响应。
            for key, mask in sorted(selector.select(remaining()), key=lambda event: event[1]):
                remaining()
                try:
                    if mask & selectors.EVENT_WRITE:
                        sent = os.write(key.fd, pending)
                        pending = pending[sent:]
                        if not pending:
                            selector.unregister(proc.stdin)
                        continue
                    chunk = os.read(key.fd, min(65536, budget + 1))
                except BlockingIOError:
                    continue
                if not chunk:
                    raise QuotaError("额度服务提前退出")
                budget -= len(chunk)
                if budget < 0:
                    raise QuotaError("额度响应超过大小限制")
                # 统一经由 buf 按换行逐帧切割，兼容跨包 UTF-8 与同包粘连多条通知/响应。
                buf.extend(chunk)
                result = _consume_rpc_frames(buf, expected_id, bool(pending), remaining, is_init=is_init)
                if result is not None:
                    return result


def _rpc_exchange(proc, deadline, stop_event):
    """在同一个总截止时间内完成非阻塞握手、请求和按行收包。"""
    buf = bytearray()
    reader = PipeReader(proc.stdout) if IS_WINDOWS else None
    try:
        init_req = _rpc_frame(id=1, method="initialize", params={"clientInfo": {"name": "codex-metrics", "version": "3.3"}})
        _rpc_roundtrip(proc, buf, init_req, 1, deadline, stop_event, is_init=True, reader=reader)
        read_req = _rpc_frame(method="initialized", params={}) + _rpc_frame(
            id=2, method="account/rateLimits/read", params={"excludeResetCreditDetails": True}
        )
        return _rpc_roundtrip(proc, buf, read_req, 2, deadline, stop_event, is_init=False, reader=reader)
    finally:
        if reader is not None:
            reader.close()


def _file_signature(path: Path | str | None):
    """获取文件轻量 stat 指纹，用于检测认证凭据或可执行文件变更。"""
    if not path:
        return None
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _close_process(proc) -> None:
    """安全关闭子进程管道并确保进程完全回收。"""
    if proc is None:
        return
    for pipe in (proc.stdin, proc.stdout):
        try:
            if pipe is not None:
                pipe.close()
        except OSError:
            pass
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        except OSError:
            pass


class LiveSession:
    """活跃期短保活的 codex app-server stdio 会话：复用握手连接，空闲或异常立即回收。"""

    # 单次待机排空积压异步通知的字节预算
    _DRAIN_LIMIT = 512 * 1024
    # 复用旧会话时适合静默销毁并立即冷启动重连一次的可恢复错误集合（不含 429 限流）
    _RECOVERABLE_REUSE_ERRORS = frozenset({
        "额度服务提前退出",
        "额度接口网络连接失败",
        "额度接口请求超时",
        "额度服务响应顺序异常",
        "额度接口鉴权失败（401）",
    })

    def __init__(self, *, binary_finder=find_codex_binary,
                 auth_path: Path | None = None,
                 idle_ttl: float = SESSION_IDLE_TTL,
                 max_age: float = SESSION_MAX_AGE,
                 max_requests: int = SESSION_MAX_REQUESTS):
        self._binary_finder = binary_finder
        self._auth_path = auth_path if auth_path is not None else (Path.home() / ".codex" / "auth.json")
        self._idle_ttl = idle_ttl
        self._max_age = max_age
        self._max_requests = max_requests
        self._proc = None
        self._reader: PipeReader | None = None
        self._tmp_dir = None
        self._buf = bytearray()
        self._next_id = 2
        self._requests = 0
        self._started_at = 0.0
        self._last_used_at = 0.0
        self._bin_path = None
        self._bin_sig = None
        self._auth_sig = None
        self.last_reused = False
        self.last_recovered = False

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def close(self) -> None:
        reader, self._reader = self._reader, None
        proc, self._proc = self._proc, None
        tmp_dir, self._tmp_dir = self._tmp_dir, None
        if reader is not None:
            reader.close()
        self._buf.clear()
        self._next_id = 2
        self._requests = 0
        self._started_at = 0.0
        self._last_used_at = 0.0
        self._bin_path = None
        self._bin_sig = None
        self._auth_sig = None
        _close_process(proc)
        if tmp_dir is not None:
            try:
                tmp_dir.cleanup()
            except OSError:
                pass

    def _drain_notifications(self) -> bool:
        """非阻塞排空待机期间后端推送的异步通知；若遇 EOF、超限或带 id 异常响应则返回 False。"""
        if not self.is_alive():
            return False
        drained = 0
        if IS_WINDOWS:
            if self._reader is None:
                return False
            while True:
                try:
                    has_item, chunk = self._reader.read_nowait()
                except OSError:
                    return False
                if not has_item:
                    break
                if chunk is None:
                    return False
                drained += len(chunk)
                if drained > self._DRAIN_LIMIT:
                    return False
                self._buf.extend(chunk)
        else:
            fd = self._proc.stdout.fileno()
            os.set_blocking(fd, False)
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    break
                except OSError:
                    return False
                if not chunk:
                    return False
                drained += len(chunk)
                if drained > self._DRAIN_LIMIT:
                    return False
                self._buf.extend(chunk)
        # 检查已收到的完整行，确保仅包含无 id 的通知帧
        while b"\n" in self._buf:
            idx = self._buf.index(b"\n")
            line = bytes(self._buf[:idx])
            del self._buf[:idx + 1]
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(msg, dict) and "id" in msg:
                return False
        # 待机排空后若仍残留未闭合半行分片，判定连接不干净触发重建，避免污染下一次请求。
        if self._buf:
            return False
        return True

    def poll_health(self) -> None:
        """供守护进程心跳周期调用：空闲超时、超龄或管道异常时立即回收子进程与临时目录。"""
        if self._proc is None:
            return
        now = time.monotonic()
        if (self._proc.poll() is not None
                or (now - self._last_used_at) >= self._idle_ttl
                or (now - self._started_at) >= self._max_age
                or not self._drain_notifications()):
            self.close()

    def _needs_rebuild(self, codex_bin: str) -> bool:
        if not self.is_alive():
            return True
        now = time.monotonic()
        if (now - self._last_used_at) >= self._idle_ttl:
            return True
        if (now - self._started_at) >= self._max_age or self._requests >= self._max_requests:
            return True
        if codex_bin != self._bin_path or _file_signature(codex_bin) != self._bin_sig:
            return True
        if _file_signature(self._auth_path) != self._auth_sig:
            return True
        if not self._drain_notifications():
            return True
        return False

    def _start(self, codex_bin: str, deadline: float, stop_event) -> None:
        self.close()
        tmp_dir = tempfile.TemporaryDirectory(prefix="codex-metrics-quota-")
        try:
            argv = build_command_argv(codex_bin, ["app-server", "--stdio", "--log-dir", tmp_dir.name])
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, **hidden_popen_kwargs(),
            )
            self._tmp_dir = tmp_dir
            self._proc = proc
            self._reader = PipeReader(proc.stdout) if IS_WINDOWS else None
            self._buf = bytearray()
            self._bin_path = codex_bin
            self._bin_sig = _file_signature(codex_bin)
            self._auth_sig = _file_signature(self._auth_path)
            init_req = _rpc_frame(
                id=1, method="initialize", params={"clientInfo": {"name": "codex-metrics", "version": "3.3"}}
            )
            _rpc_roundtrip(proc, self._buf, init_req, 1, deadline, stop_event, is_init=True, reader=self._reader)
            # 紧接着在首轮查询时与 initialized 合并发送，避免单独一次无响应写等待。
            self._next_id = 2
            self._requests = 0
            now = time.monotonic()
            self._started_at = now
            self._last_used_at = now
        except BaseException:
            if self._tmp_dir is None:
                try:
                    tmp_dir.cleanup()
                except OSError:
                    pass
            self.close()
            raise

    def fetch(self, timeout: float = RPC_TIMEOUT, stop_event=None) -> dict:
        """优先复用已有保活会话查询额度；复用遇断连时在总超时内透明重建一次，其它异常立即销毁。"""
        deadline = time.monotonic() + timeout
        if stop_event is None:
            stop_event = threading.Event()
        if stop_event.is_set():
            raise QuotaError("实时额度查询已取消")
        codex_bin = self._binary_finder()
        if not codex_bin:
            self.close()
            raise QuotaError("未找到官方 codex 可执行文件")

        self.last_recovered = False
        recovered = False
        for attempt in range(2):
            reused = not self._needs_rebuild(codex_bin)
            self.last_reused = reused
            try:
                if not reused:
                    self._start(codex_bin, deadline, stop_event)
                    req_id = 2
                    payload = _rpc_frame(method="initialized", params={}) + _rpc_frame(
                        id=req_id, method="account/rateLimits/read", params={"excludeResetCreditDetails": True}
                    )
                else:
                    req_id = self._next_id
                    payload = _rpc_frame(
                        id=req_id, method="account/rateLimits/read", params={"excludeResetCreditDetails": True}
                    )
                result = _rpc_roundtrip(
                    self._proc, self._buf, payload, req_id, deadline, stop_event,
                    is_init=False, reader=self._reader,
                )
                self._next_id = req_id + 1
                self._requests += 1
                self._last_used_at = time.monotonic()
                self.last_recovered = recovered
                return result
            except (QuotaError, OSError) as exc:
                self.close()
                # 复用旧连接遇可恢复断连/旧状态错误且剩余超时充裕时，静默冷启动重建并立即重试一次。
                can_retry = (
                    attempt == 0 and reused and not stop_event.is_set()
                    and (deadline - time.monotonic()) > 3.0
                    and (
                        isinstance(exc, (OSError, RpcTimeoutError))
                        or str(exc) in self._RECOVERABLE_REUSE_ERRORS
                    )
                )
                if can_retry:
                    recovered = True
                    continue
                # 注意：Python 中 RpcTimeoutError 继承自 TimeoutError (OSError 子类)，
                # 必须先保留 QuotaError / TimeoutError 语义，再将其余底层 OSError 归类为通信失败。
                if isinstance(exc, QuotaError):
                    raise
                if isinstance(exc, TimeoutError):
                    raise TimeoutError("查询实时额度超时") from None
                if isinstance(exc, OSError):
                    raise QuotaError("额度服务启动或通信失败") from None
                raise
            except TimeoutError:
                self.close()
                raise TimeoutError("查询实时额度超时") from None
            except BaseException:
                self.close()
                raise
        raise QuotaError("额度接口查询失败")


def fetch_rate_limits(timeout: float = RPC_TIMEOUT, stop_event=None, session: LiveSession | None = None) -> dict:
    """读取实时额度：传入 session 时复用活跃短保活会话，否则使用一次性短连接并立即回收。"""
    if session is not None:
        return session.fetch(timeout=timeout, stop_event=stop_event)
    deadline = time.monotonic() + timeout
    if stop_event is None:
        stop_event = threading.Event()
    if stop_event.is_set():
        raise QuotaError("实时额度查询已取消")
    codex_bin = find_codex_binary()
    if not codex_bin:
        raise QuotaError("未找到官方 codex 可执行文件")

    # 单独在主线程使用时也能响应终止信号；已有的守护进程和命令行处理器优先。
    own_handler = (hasattr(signal, "SIGTERM")
                   and threading.current_thread() is threading.main_thread()
                   and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL)
    if own_handler:
        signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
    try:
        with tempfile.TemporaryDirectory(prefix="codex-metrics-quota-") as tmp_dir:
            argv = build_command_argv(codex_bin, ["app-server", "--stdio", "--log-dir", tmp_dir])
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, **hidden_popen_kwargs(),
            )
            try:
                return _rpc_exchange(proc, deadline, stop_event)
            finally:
                _close_process(proc)
    except RpcTimeoutError:
        raise
    except TimeoutError:
        raise TimeoutError("查询实时额度超时") from None
    except OSError:
        raise QuotaError("额度服务启动或通信失败") from None
    finally:
        if own_handler:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)


DB_TIMEOUT = 1.5
COLLECTOR_WAIT = 3.0
# 覆盖 30 秒 RPC、子进程回收以及成功和错误记录各一次有界写库。
QUOTA_WAIT = 42.0


class SyncResult(NamedTuple):
    status: str
    changed: bool = False
    error: str | None = None
    retry: bool = False
    delay: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status in ("updated", "unchanged", "cached")


@contextmanager
def _exclusive(path, timeout, stop_event):
    """统一按单调时钟限时等待文件锁，关停可中断等待（跨 POSIX / Windows）。"""
    fd = open_lock_fd(Path(path))
    with os.fdopen(fd, "r+b") as lock:
        deadline = time.monotonic() + timeout
        waited = False
        pause = 0.002
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError()
            if try_lock_fd(fd, exclusive=True):
                break
            waited = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LockTimeoutError("等待文件锁超时") from None
            pause = min(remaining, pause)
            if stop_event is None:
                time.sleep(pause)
            else:
                stop_event.wait(pause)
            pause = min(0.05, pause * 2)
        try:
            yield lock, waited
        finally:
            try:
                unlock_fd(fd)
            except OSError:
                pass


def collector_lock(folder: Path, stop_event=None):
    return _exclusive(folder / "collector.lock", COLLECTOR_WAIT, stop_event)


def _open_db(folder: Path) -> sqlite3.Connection:
    # 初始化和迁移由命令入口在采集锁下完成，此处只连接现有数据库。
    target = folder / "metrics.sqlite3"
    if target.is_symlink():
        raise QuotaError("统计数据库路径无效")
    db = sqlite3.connect(target.absolute().as_uri() + "?mode=rw", uri=True, timeout=DB_TIMEOUT)
    db.row_factory = sqlite3.Row
    return db


def _sync_state(folder):
    with closing(_open_db(folder)) as db:
        return db.execute("SELECT * FROM quota_sync_state WHERE singleton=1").fetchone()


def refresh_marker(folder):
    """在命令初始化和本地采集前记录同步代次，避免错过排队期间的查询结果。"""
    try:
        if folder.is_symlink():
            return None
        try:
            (folder / "metrics.sqlite3").lstat()
        except FileNotFoundError:
            return 0
        state = _sync_state(folder)
        return (state["last_attempt_at"] or 0) if state else 0
    except (sqlite3.Error, OSError, QuotaError):
        return None


def _record_turn(receipt, data):
    """独立记录锁交接，不改变用于冲突补拉的 quota.lock 修改时间。"""
    fd = receipt.fileno()
    # 定长单次写入，避免进程在写入和截断之间退出时留下旧尾部。
    data = data.ljust(32)
    if is_unlinked_or_multi_linked(fd) or pwrite_at(fd, data, 0) != len(data):
        raise QuotaError("额度锁交接失败")


@contextmanager
def _quota_turn(folder, stop_event):
    """按固定顺序取锁。交接记录保护到额度锁释放之后，覆盖整个收尾窗口。"""
    entered = time.monotonic_ns()
    with _exclusive(folder / "quota.lock", QUOTA_WAIT, stop_event) as (lock, waited):
        with _exclusive(folder / "quota.state", COLLECTOR_WAIT, stop_event) as (receipt, _):
            state = _sync_state(folder)
            attempt = (state["last_attempt_at"] or 0) if state else 0
            # P 后跟发起前的库内代次，C 表示已提交。正常交接完成后仅存放锁时刻。
            baseline = b"P" + repr(float(attempt)).encode("ascii")
            prior = pread_at(receipt.fileno(), 32, 0).rstrip()
            # 进程可能在提交之后、清标记之前崩溃。数据库已推进时仍认可该提交。
            if prior.startswith(b"P"):
                try:
                    confirmed = float(prior[1:]) < attempt
                except ValueError:
                    confirmed = False
            else:
                confirmed = prior == b"C" or (prior.isdigit() and entered <= int(prior) <= time.monotonic_ns())
            unresolved = waited and not confirmed
            if not waited and prior.startswith(b"P"):
                _record_turn(receipt, b"")
            try:
                yield lock, receipt, state, attempt, baseline, unresolved
            finally:
                # 先放额度锁，再写交接时刻。下一位须等记录锁释放，才能区分
                # 正常收尾与未提交就退出的持锁者。后者的标记保留到独立调用接手。
                try:
                    unlock_fd(lock.fileno())
                except OSError:
                    pass
                if not unresolved and pread_at(receipt.fileno(), 32, 0).rstrip() != baseline:
                    _record_turn(receipt, str(time.monotonic_ns()).encode("ascii"))


def _sync_locked(folder, lock, started, timeout, stop_event, backoff, receipt,
                 *, session: LiveSession | None = None, max_backoff: float = MAX_BACKOFF):
    try:
        payload = fetch_rate_limits(timeout=timeout, stop_event=stop_event, session=session)
        observed = time.time()
        with collector_lock(folder, stop_event), closing(_open_db(folder)) as db:
            changed, retry = _persist_live(db, payload, observed, started_at=started)
    except Exception as exc:
        if stop_event is not None and stop_event.is_set():
            return SyncResult("failed", error="额度查询已停止")
        error = safe_error(exc)
        wait_delay = failure_wait_delay(backoff, error, max_backoff)
        changed = False
        try:
            with collector_lock(folder, stop_event), closing(_open_db(folder)) as db:
                changed = _write_error(db, started, error, time.time() + wait_delay)
                _record_turn(receipt, b"C")
        except Exception as record_error:
            logging.getLogger("codexmetrics").warning("同步错误未能写入：%s", safe_error(record_error))
        return SyncResult("failed", changed, error, delay=wait_delay)
    _record_turn(receipt, b"C")
    if retry:
        # 只在发生竞争时唤醒外部守护进程，真实结果始终由同步表提供。
        touch_open_file(lock.fileno(), folder / "quota.lock")
        return SyncResult("failed", changed, "额度存在时序冲突，等待补拉确认", True, EVENT_COOLDOWN)
    return SyncResult("updated" if changed else "unchanged", changed)


def sync_once(folder: Path, *, force=False, min_age=0.0, timeout=RPC_TIMEOUT,
              stop_event=None, backoff=POLL_INTERVAL, marker=None,
              session: LiveSession | None = None, max_backoff: float = MAX_BACKOFF) -> SyncResult:
    """先取得额度锁，网络等待不占采集锁。并发调用只认可本轮已提交的结果。"""
    try:
        previous = refresh_marker(folder) if marker is None else marker
        with _quota_turn(folder, stop_event) as (lock, receipt, state, attempt, baseline, unresolved):
            now = time.time()
            success = state["last_success_at"] if state else None
            age = now - success if success is not None else math.inf
            pending = state["retry_at"] if state else None
            delay = (pending - now) if pending else 0.0
            if previous is not None and attempt != previous:
                if not attempt:
                    return SyncResult("failed", error="并发刷新未能确认结果")
                if pending:
                    return SyncResult("failed", error="额度存在时序冲突，等待补拉确认",
                                      retry=True, delay=min(EVENT_COOLDOWN, max(0.05, delay)))
                if state["last_error"] is not None or not (0 <= age <= LIVE_FRESH_WINDOW):
                    return SyncResult("failed", error="并发额度查询失败")
                return SyncResult("unchanged")
            if unresolved:
                return SyncResult("failed", error="并发刷新未能确认结果")
            if not force and state:
                # 代次可能因时钟回拨而领先墙钟，退避只依据实际截止时间。
                until = state["backoff_until"]
                if state["last_error"] is not None and until and 0 < until - now <= MAX_BACKOFF:
                    return SyncResult("failed", error="额度查询失败，稍后重试", delay=until - now)
                if 0 < delay <= EVENT_COOLDOWN:
                    return SyncResult("failed", error="等待补拉确认", retry=True, delay=delay)
                if (min_age > 0 and not pending and state["last_source"] == "live"
                        and state["last_error"] is None and 0 <= age <= min(min_age, LIVE_FRESH_WINDOW)):
                    return SyncResult("cached")
            _record_turn(receipt, baseline)
            return _sync_locked(folder, lock, now, timeout, stop_event, backoff, receipt,
                                session=session, max_backoff=max_backoff)
    except Exception as exc:
        return SyncResult("failed", error=safe_error(exc))


def skydive_fingerprint() -> tuple[tuple[str, int, int], ...]:
    """只读 stat 探测 macOS Skydive 任务库写入变化，用于触发额度刷新。"""
    if not IS_MACOS or not SKYDIVE_TASKS_ROOT.is_dir() or SKYDIVE_TASKS_ROOT.is_symlink():
        return ()
    entries: list[tuple[str, int, int]] = []
    try:
        for child in SKYDIVE_TASKS_ROOT.iterdir():
            if child.is_symlink() or not child.is_dir():
                continue
            for name in ("primary.sqlite3", "primary.sqlite3-wal"):
                target = child / name
                try:
                    st = target.stat()
                    entries.append((f"{child.name}/{name}", st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
    except OSError:
        return ()
    entries.sort()
    return tuple(entries)


def _retry_signal(folder):
    try:
        return (folder / "quota.lock").stat().st_mtime_ns
    except OSError:
        return None


def _quota_needs_quick_sync(folder: Path) -> bool:
    """只读判断当前额度表是否因 rollout 新变更或补拉排期需要 10 秒内快速确认。"""
    try:
        state = _sync_state(folder)
        if state is None:
            return True
        return state["last_source"] != "live" or state["retry_at"] is not None
    except (sqlite3.Error, OSError, QuotaError):
        return False


def run_loop(folder: Path, notify_changed, stop_event: threading.Event,
             wakeup_event: threading.Event, logger=None) -> None:
    """常态严格按 30s/180s 周期保活复用查询，仅在额度变动或冲突补拉时走 10s 快速确认。"""
    last_sky = None
    last_signal = _retry_signal(folder)
    last_activity = time.monotonic()
    prev_mono = last_activity
    prev_wall = time.time()
    last_done = next_due = backoff_until = 0.0
    backoff = POLL_INTERVAL
    last_error = None
    wake_force = False
    urgent = False
    session = LiveSession()
    try:
        while not stop_event.is_set():
            try:
                now = time.monotonic()
                wall = time.time()
                if detect_system_wake(prev_wall, wall, prev_mono, now):
                    # 系统刚从休眠唤醒：立即丢弃休眠前失效的长连接，并释放非 429 的历史长退避。
                    session.close()
                    if not (last_error and "429" in last_error):
                        backoff = POLL_INTERVAL
                        settle_at = now + WAKE_SETTLE_DELAY
                        had_backoff = backoff_until > now or last_error is not None
                        if had_backoff:
                            backoff_until = settle_at
                            next_due = settle_at
                            wake_force = True
                            if logger:
                                logger.info(
                                    "检测到系统休眠唤醒，已重置退避并在 %.0f 秒后重连同步",
                                    WAKE_SETTLE_DELAY,
                                )
                        elif next_due > settle_at:
                            next_due = settle_at
                prev_mono = now
                prev_wall = wall
                session.poll_health()
                sky = skydive_fingerprint()
                active = wakeup_event.is_set()
                if active:
                    wakeup_event.clear()
                sky_changed = last_sky is not None and sky != last_sky
                last_sky = sky
                if active or sky_changed:
                    last_activity = now
                    # 普通活动与 Skydive 活跃信号均仅维持 30s 正常周期；
                    # 仅当本地 rollout 实际写入了额度变化或存在补拉排期时才走 10s 快速确认。
                    if _quota_needs_quick_sync(folder):
                        urgent = True
                    next_due = compute_next_due(now, last_done, last_activity, next_due, urgent=urgent)
                signal_stamp = _retry_signal(folder)
                if signal_stamp != last_signal:
                    if last_signal is not None:
                        urgent = True
                        next_due = compute_next_due(now, last_done, last_activity, next_due, urgent=True)
                    last_signal = signal_stamp
                if now >= backoff_until and now >= next_due:
                    urgent = False
                    use_wake_force = wake_force
                    wake_force = False
                    started_mono = now
                    max_bo = current_max_backoff(now, last_activity)
                    result = sync_once(
                        folder, force=use_wake_force, stop_event=stop_event, backoff=backoff,
                        session=session, max_backoff=max_bo,
                    )
                    if stop_event.is_set():
                        break
                    after = time.monotonic()
                    last_done = after
                    elapsed = after - started_mono
                    if result.ok:
                        backoff = POLL_INTERVAL
                        last_error = None
                        next_due = after + current_poll_interval(after, last_activity)
                        if logger and session.last_recovered:
                            logger.info("实时额度复用会话遇断连已自动重建恢复（耗时 %.1f 秒）", elapsed)
                        elif logger and elapsed >= SLOW_SYNC_LOG_THRESHOLD:
                            mode = "复用会话" if session.last_reused else "冷启动"
                            logger.info("实时额度同步较慢：耗时 %.1f 秒（%s）", elapsed, mode)
                    else:
                        max_bo_after = current_max_backoff(after, last_activity)
                        wait_delay = result.delay or failure_wait_delay(backoff, result.error, max_bo_after)
                        backoff_until = next_due = after + wait_delay
                        if not result.retry:
                            last_error = result.error
                            backoff = next_failure_backoff(backoff, result.error, max_bo_after)
                            if logger:
                                logger.warning("实时额度查询失败：%s", result.error)
                    if result.changed:
                        notify_changed()
                due = compute_next_due(time.monotonic(), last_done, last_activity, next_due, urgent=urgent)
                delay = max(backoff_until, due) - time.monotonic()
                stop_event.wait(max(0.05, min(WATCH_TICK, delay)))
            except Exception as exc:
                session.close()
                if logger:
                    logger.warning("实时额度轮询异常：%s", safe_error(exc))
                now_err = time.monotonic()
                last_done = now_err
                max_bo_err = current_max_backoff(now_err, last_activity)
                backoff_until = next_due = now_err + min(max_bo_err, backoff)
                backoff = min(max_bo_err, backoff * 2)
                stop_event.wait(WATCH_TICK)
    finally:
        session.close()
