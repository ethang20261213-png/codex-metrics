"""live_quota 回归测试：覆盖 resets_at 抖动棘轮、新鲜 live 保护与脱敏错误分类。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
MODULE_DIR = ROOT_DIR / "core"
if str(MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(MODULE_DIR))

import live_quota
import enrichment


def _make_fake_codex(base: Path, name: str, py_body: str) -> str:
    """跨平台构造可执行假 codex 进程（POSIX 用 executable shebang，Windows 用 .cmd 包装）。"""
    if os.name == "nt":
        py_path = base / f"{name}.py"
        cmd_path = base / f"{name}.cmd"
        py_path.write_text(py_body, encoding="utf-8")
        cmd_path.write_text(f'@echo off\r\n"{sys.executable}" "{py_path}" %*\r\n', encoding="utf-8")
        return str(cmd_path)
    script_path = base / name
    script_path.write_text(f"#!{sys.executable}\n" + py_body, encoding="utf-8")
    script_path.chmod(0o700)
    return str(script_path)


def _make_db() -> sqlite3.Connection:
    """创建内存 SQLite 数据库并初始化额度相关表结构。"""
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    live_quota.setup(db)
    return db


def _rollout_payload(used: float, resets_at: int, window_minutes: int = 10080) -> dict:
    """构造标准 rollout token_count.rate_limits 负载。"""
    return {
        "limit_id": "codex",
        "plan_type": "prolite",
        "primary": {
            "used_percent": used,
            "window_minutes": window_minutes,
            "resets_at": resets_at,
        },
        "secondary": None,
        "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
    }


def _live_payload(used: int, resets_at: int, window_minutes: int = 10080) -> dict:
    """构造标准 app-server account/rateLimits/read 返回负载。"""
    snap = {
        "limitId": "codex",
        "limitName": None,
        "primary": {
            "usedPercent": used,
            "windowDurationMins": window_minutes,
            "resetsAt": resets_at,
        },
        "secondary": None,
        "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
        "planType": "prolite",
        "rateLimitReachedType": None,
        "spendControlReached": False,
        "individualLimit": None,
    }
    return {
        "ordinaryUsageAllowed": True,
        "rateLimits": snap,
        "rateLimitsByLimitId": {"codex": snap},
    }


def _fetch_primary(db: sqlite3.Connection) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM rate_limits_buckets WHERE limit_id='codex' AND slot='primary'"
    ).fetchone()
    assert row is not None
    return row


class TestResetJitterAndRatchet(unittest.TestCase):
    """验证同周期 resets_at 抖动不会锁死更新或破坏实时状态。"""

    def test_rollout_drift_does_not_lock_out_normal_resets_at(self) -> None:
        # 复现 2026-12-26 真实故障：偶发长尾漂移 +29s 写入后，后续正常事件应继续更新并收敛水位
        db = _make_db()
        base_ts = 1798256700.0
        live_quota.record_rollout_buckets(db, _rollout_payload(12.0, 1798860836), base_ts)
        live_quota.record_rollout_buckets(db, _rollout_payload(13.0, 1798860807), base_ts + 10)
        live_quota.record_rollout_buckets(db, _rollout_payload(15.0, 1798860807), base_ts + 25)
        db.commit()

        row = _fetch_primary(db)
        self.assertEqual(row["used_percent"], 15.0)
        self.assertEqual(row["remaining_percent"], 85)
        self.assertEqual(row["resets_at"], 1798860807.0)

    def test_rollout_drift_does_not_overwrite_fresh_live_snapshot(self) -> None:
        # 复现 11:50:13 -> 11:50:15 故障：新鲜 live 刚落库，2 秒后的同数值漂移 rollout 不应覆盖
        db = _make_db()
        live_ts = 1798257013.0
        live_quota._persist_live(db, _live_payload(16, 1798860807), live_ts, started_at=live_ts - 1.0)
        live_quota.record_rollout_buckets(db, _rollout_payload(16.0, 1798860845), live_ts + 2.0)
        db.commit()

        row = _fetch_primary(db)
        self.assertEqual(row["source"], "live")
        self.assertEqual(row["confirmed_at"], live_ts)
        self.assertEqual(row["resets_at"], 1798860807.0)

    def test_rollout_higher_usage_updates_value_without_inflating_live_resets_at(self) -> None:
        # 新鲜 live 后额度真的上涨，rollout 应立刻反映新百分比，但保持同周期权威 resets_at
        db = _make_db()
        live_ts = 1798257013.0
        live_quota._persist_live(db, _live_payload(16, 1798860807), live_ts, started_at=live_ts - 1.0)
        live_quota.record_rollout_buckets(db, _rollout_payload(18.0, 1798860849), live_ts + 5.0)
        db.commit()

        row = _fetch_primary(db)
        self.assertEqual(row["used_percent"], 18.0)
        self.assertEqual(row["remaining_percent"], 82)
        self.assertEqual(row["resets_at"], 1798860807.0)

    def test_rollout_genuine_previous_period_is_still_rejected(self) -> None:
        # 跨过完整 7 天周期后，迟到的旧周期 rollout 仍必须被拒绝
        db = _make_db()
        new_reset = 1798860807 + 10080 * 60
        ts = 1798860820.0
        live_quota.record_rollout_buckets(db, _rollout_payload(1.0, new_reset), ts)
        live_quota.record_rollout_buckets(db, _rollout_payload(95.0, 1798860807), ts + 2.0)
        db.commit()

        row = _fetch_primary(db)
        self.assertEqual(row["used_percent"], 1.0)
        self.assertEqual(row["resets_at"], float(new_reset))

    def test_rollout_genuine_new_period_resets_usage_to_zero(self) -> None:
        # 真正跨入新 5 小时周期时，允许用量从 80% 归零
        db = _make_db()
        old_reset = 1798800000
        new_reset = old_reset + 300 * 60
        live_quota.record_rollout_buckets(db, _rollout_payload(80.0, old_reset, 300), old_reset - 60.0)
        live_quota.record_rollout_buckets(db, _rollout_payload(0.0, new_reset, 300), old_reset + 10.0)
        db.commit()

        row = _fetch_primary(db)
        self.assertEqual(row["used_percent"], 0.0)
        self.assertEqual(row["resets_at"], float(new_reset))

    def test_short_window_new_and_previous_period_detection(self) -> None:
        # 极短 1 分钟窗口：±10s 视为同周期且收敛 resets_at，跨 60s 准确识别新旧周期
        db = _make_db()
        base = 1798800000
        live_quota.record_rollout_buckets(db, _rollout_payload(40.0, base + 10, 1), base - 30.0)
        live_quota.record_rollout_buckets(db, _rollout_payload(50.0, base, 1), base - 20.0)
        mid = _fetch_primary(db)
        self.assertEqual(mid["used_percent"], 50.0)
        self.assertEqual(mid["resets_at"], float(base))
        live_quota.record_rollout_buckets(db, _rollout_payload(0.0, base + 60, 1), base + 2.0)
        live_quota.record_rollout_buckets(db, _rollout_payload(90.0, base, 1), base + 5.0)
        db.commit()

        row = _fetch_primary(db)
        self.assertEqual(row["used_percent"], 0.0)
        self.assertEqual(row["resets_at"], float(base + 60))

    def test_live_sync_accepts_same_period_correction_and_rejects_previous_period(self) -> None:
        # 即使库内因 rollout 漂移偏高，live 权威值应能直接修正；但真旧周期仍应拒绝并触发补拉
        db = _make_db()
        ts = 1798257000.0
        live_quota.record_rollout_buckets(db, _rollout_payload(15.0, 1798860849), ts)
        db.commit()

        changed, retry = live_quota._persist_live(
            db, _live_payload(16, 1798860807), ts + 5.0, started_at=ts + 4.0
        )
        self.assertTrue(changed)
        self.assertFalse(retry)
        row = _fetch_primary(db)
        self.assertEqual(row["source"], "live")
        self.assertEqual(row["resets_at"], 1798860807.0)

        # 构造跨 7 天的旧周期 live 响应，确认仍被拦截
        old_reset = 1798860807 - 10080 * 60
        _, retry_old = live_quota._persist_live(
            db, _live_payload(99, old_reset), ts + 20.0, started_at=ts + 19.0
        )
        self.assertTrue(retry_old)
        state = db.execute("SELECT last_error FROM quota_sync_state WHERE singleton=1").fetchone()
        self.assertEqual(state["last_error"], "收到旧周期额度，等待重新确认")

    def test_live_not_blocked_by_same_or_older_in_flight_rollout(self) -> None:
        # 复现多智能体高并发活锁：live 请求飞行期间 rollout 写入同周期、同值（或更低值）不应阻挡确认
        db = _make_db()
        started = 1798257400.0
        # 飞行期间（started + 1s）rollout 写入 22.0%（并带漂移 resets_at）
        live_quota.record_rollout_buckets(db, _rollout_payload(22.0, 1798860845), started + 1.0)
        db.commit()

        # started + 2.5s 时 live 返回同周期 22% 权威值
        changed, retry = live_quota._persist_live(
            db, _live_payload(22, 1798860807), started + 2.5, started_at=started
        )
        self.assertTrue(changed)
        self.assertFalse(retry)
        row = _fetch_primary(db)
        self.assertEqual(row["source"], "live")
        self.assertEqual(row["confirmed_at"], started + 2.5)
        self.assertEqual(row["resets_at"], 1798860807.0)
        state = db.execute("SELECT retry_at, last_source FROM quota_sync_state WHERE singleton=1").fetchone()
        self.assertIsNone(state["retry_at"])
        self.assertEqual(state["last_source"], "live")

    def test_live_still_defers_to_newer_in_flight_rollout(self) -> None:
        # 飞行期间若 rollout 确实推进到更高用量，则 live 旧值不得倒退覆盖，需安排补拉
        db = _make_db()
        started = 1798257400.0
        live_quota.record_rollout_buckets(db, _rollout_payload(23.0, 1798860807), started + 1.0)
        db.commit()

        _, retry = live_quota._persist_live(
            db, _live_payload(22, 1798860807), started + 2.5, started_at=started
        )
        self.assertTrue(retry)
        row = _fetch_primary(db)
        self.assertEqual(row["used_percent"], 23.0)
        self.assertEqual(row["source"], "rollout")


class TestResilienceAndErrorClassification(unittest.TestCase):
    """验证超时预算、活跃退避上限以及脱敏后的细粒度错误分类。"""

    def _run_fake_rpc(self, script: str, timeout: float = 1.0) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        try:
            live_quota._rpc_exchange(proc, time.monotonic() + timeout, threading.Event())
        finally:
            for pipe in (proc.stdin, proc.stdout):
                try:
                    if pipe is not None:
                        pipe.close()
                except OSError:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_timeout_and_backoff_budgets(self) -> None:
        self.assertGreaterEqual(live_quota.RPC_TIMEOUT, 25.0)
        self.assertGreaterEqual(live_quota.QUOTA_WAIT, live_quota.RPC_TIMEOUT + 10.0)
        self.assertTrue(hasattr(live_quota, "ACTIVE_MAX_BACKOFF"))
        self.assertLess(live_quota.ACTIVE_MAX_BACKOFF, live_quota.MAX_BACKOFF)
        self.assertEqual(live_quota.current_max_backoff(100.0, 90.0), live_quota.ACTIVE_MAX_BACKOFF)
        self.assertEqual(live_quota.current_max_backoff(1000.0, 90.0), live_quota.MAX_BACKOFF)

    def test_rpc_error_classification_429_and_network_sanitized(self) -> None:
        cases = [
            (
                "failed to fetch codex rate limits: HTTP 429 Too Many Requests Bearer sk-secret1234567890",
                "429",
            ),
            (
                "failed to fetch codex rate limits: error sending request for url (https://chatgpt.com/backend-api/wham/usage)",
                "网络",
            ),
            (
                "failed to fetch codex rate limits: HTTP 401 Unauthorized account_id=abc",
                "401",
            ),
            (
                "failed to fetch codex rate limits: HTTP 503 Service Unavailable",
                "503",
            ),
        ]
        for raw_msg, expected_token in cases:
            script = (
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    req = json.loads(line)\n"
                "    if req.get('id') == 1:\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':1,'result':{}}), flush=True)\n"
                "    elif req.get('id') == 2:\n"
                f"        print(json.dumps({{'jsonrpc':'2.0','id':2,'error':{{'code':-32000,'message':{raw_msg!r}}}}}), flush=True)\n"
                "        break\n"
            )
            with self.assertRaises(live_quota.QuotaError) as ctx:
                self._run_fake_rpc(script)
            msg = live_quota.safe_error(ctx.exception)
            self.assertIn(expected_token, msg)
            self.assertNotIn("chatgpt.com", msg)
            self.assertNotIn("sk-secret", msg)
            self.assertNotIn("account_id", msg)

    def test_distinguishes_handshake_response_and_lock_timeouts(self) -> None:
        # 1. 握手阶段无响应 -> 启动/初始化超时
        with self.assertRaises(Exception) as init_ctx:
            self._run_fake_rpc("import time; time.sleep(5)", timeout=0.25)
        init_msg = live_quota.safe_error(init_ctx.exception)

        # 2. 握手完成但额度接口无响应 -> 额度接口响应超时
        hang_read = (
            "import json, sys, time\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    if req.get('id') == 1:\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':1,'result':{}}), flush=True)\n"
            "    elif req.get('id') == 2:\n"
            "        time.sleep(5)\n"
        )
        with self.assertRaises(Exception) as read_ctx:
            self._run_fake_rpc(hang_read, timeout=2.0)
        read_msg = live_quota.safe_error(read_ctx.exception)

        # 3. 文件锁超时 -> 等待文件锁超时
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "test.lock"
            with live_quota._exclusive(lock_path, 0.2, None):
                with self.assertRaises(Exception) as lock_ctx:
                    with live_quota._exclusive(lock_path, 0.05, None):
                        pass
            lock_msg = live_quota.safe_error(lock_ctx.exception)

        self.assertIsInstance(init_ctx.exception, TimeoutError)
        self.assertIsInstance(read_ctx.exception, TimeoutError)
        self.assertIsInstance(lock_ctx.exception, TimeoutError)
        self.assertNotEqual(init_msg, read_msg)
        self.assertNotEqual(read_msg, lock_msg)
        self.assertIn("锁", lock_msg)


class TestP0Optimization(unittest.TestCase):
    """P0 回归测试：同值 rollout 去重、活跃期长连接复用、30s 节流与 files(modified) 索引。"""

    def test_same_value_rollout_deduplicates_observed_at_writes(self) -> None:
        db = _make_db()
        ts = 1798257000.0
        # 首次写入正常 resets_at
        live_quota.record_rollout_buckets(db, _rollout_payload(39.0, 1798860807), ts)
        # 6 秒、16 秒后收到同百分比（含漂移 resets_at）的重复 rollout，不应改写 observed_at
        live_quota.record_rollout_buckets(db, _rollout_payload(39.0, 1798860807), ts + 6.0)
        live_quota.record_rollout_buckets(db, _rollout_payload(39.0, 1798860845), ts + 16.0)
        db.commit()

        row = _fetch_primary(db)
        self.assertEqual(row["used_percent"], 39.0)
        self.assertEqual(row["resets_at"], 1798860807.0)
        self.assertEqual(row["observed_at"], ts)

        # 但若已有偏高 resets_at，同百分比的正常 resets_at 仍应允许向下收敛
        db2 = _make_db()
        live_quota.record_rollout_buckets(db2, _rollout_payload(39.0, 1798860845), ts)
        live_quota.record_rollout_buckets(db2, _rollout_payload(39.0, 1798860807), ts + 6.0)
        db2.commit()
        row2 = _fetch_primary(db2)
        self.assertEqual(row2["resets_at"], 1798860807.0)
        self.assertEqual(row2["observed_at"], ts + 6.0)

    def test_rpc_timeout_30s_and_rate_limit_backoff(self) -> None:
        self.assertGreaterEqual(live_quota.RPC_TIMEOUT, 30.0)
        self.assertGreaterEqual(live_quota.QUOTA_WAIT, live_quota.RPC_TIMEOUT + 10.0)
        self.assertGreaterEqual(live_quota.next_failure_backoff(30.0, "额度接口触发限流（429）", 120.0), 60.0)
        self.assertEqual(live_quota.next_failure_backoff(30.0, "额度接口网络连接失败", 120.0), 60.0)
        self.assertEqual(live_quota.failure_wait_delay(30.0, "额度接口触发限流（429）", 120.0), 60.0)
        self.assertEqual(live_quota.failure_wait_delay(30.0, "额度接口响应超时", 120.0), 30.0)

    def test_persistent_session_reuses_connection_drains_notifications_and_reaps(self) -> None:
        # 使用轻量假 codex 脚本记录启动次数、握手次数及读取次数，并穿插异步通知
        with tempfile.TemporaryDirectory(prefix="fake-codex-") as tmp:
            counter_file = Path(tmp) / "counts.jsonl"
            auth_file = Path(tmp) / "auth.json"
            auth_file.write_text('{"v":1}', encoding="utf-8")
            fake_bin = _make_fake_codex(
                Path(tmp),
                "fake_codex",
                "import json, os, sys\n"
                f"log_path = {str(counter_file)!r}\n"
                "def log(ev):\n"
                "    with open(log_path, 'a') as f:\n"
                "        f.write(json.dumps({'pid': os.getpid(), 'ev': ev}) + '\\n')\n"
                "log('start')\n"
                "reads = 0\n"
                "while True:\n"
                "    line = sys.stdin.readline()\n"
                "    if not line:\n"
                "        break\n"
                "    msg = json.loads(line)\n"
                "    mid = msg.get('id')\n"
                "    method = msg.get('method')\n"
                "    if method == 'initialize':\n"
                "        log('init')\n"
                "        # 将握手响应与多条异步通知合并写入同一包，验证不会粘包吞掉后续响应\n"
                "        sys.stdout.write(\n"
                "            json.dumps({'jsonrpc':'2.0','id':mid,'result':{}}) + '\\n'\n"
                "            + json.dumps({'jsonrpc':'2.0','method':'remoteControl/status/changed','params':{'a':1}}) + '\\n'\n"
                "            + json.dumps({'jsonrpc':'2.0','method':'remoteControl/status/changed','params':{'a':2}}) + '\\n'\n"
                "        )\n"
                "        sys.stdout.flush()\n"
                "    elif method == 'account/rateLimits/read':\n"
                "        reads += 1\n"
                "        log(f'read:{reads}')\n"
                "        # 先推送一条后台异步通知，再返回本次结果，随后再推一条待机期积压通知\n"
                "        print(json.dumps({'jsonrpc':'2.0','method':'remoteControl/status/changed','params':{}}), flush=True)\n"
                "        snap = {'limitId':'codex','primary':{'usedPercent':10+reads,'windowDurationMins':10080,'resetsAt':1798860807}}\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'ordinaryUsageAllowed':True,'rateLimits':snap,'rateLimitsByLimitId':{'codex':snap}}}), flush=True)\n"
                "        print(json.dumps({'jsonrpc':'2.0','method':'remoteControl/status/changed','params':{'after':reads}}), flush=True)\n",
            )

            session = live_quota.LiveSession(
                binary_finder=lambda: fake_bin,
                auth_path=auth_file,
                idle_ttl=0.25,
            )
            try:
                r1 = session.fetch(timeout=5.0)
                r2 = session.fetch(timeout=5.0)
                r3 = session.fetch(timeout=5.0)
                self.assertEqual(r1["rateLimits"]["primary"]["usedPercent"], 11)
                self.assertEqual(r2["rateLimits"]["primary"]["usedPercent"], 12)
                self.assertEqual(r3["rateLimits"]["primary"]["usedPercent"], 13)
                self.assertTrue(session.is_alive())
                tmp_dir_before = session._tmp_dir.name

                # 模拟 auth.json 更新：应销毁旧连接并重建新进程
                time.sleep(0.02)
                auth_file.write_text('{"v":2}', encoding="utf-8")
                os.utime(auth_file, (time.time() + 5, time.time() + 5))
                r4 = session.fetch(timeout=5.0)
                self.assertEqual(r4["rateLimits"]["primary"]["usedPercent"], 11)
                self.assertFalse(os.path.exists(tmp_dir_before))

                # 模拟后台子进程异常退出（EOF）：下一次 fetch 应透明重连一次成功
                assert session._proc is not None
                session._proc.kill()
                session._proc.wait()
                r5 = session.fetch(timeout=5.0)
                self.assertEqual(r5["rateLimits"]["primary"]["usedPercent"], 11)

                # 等待超过空闲 TTL 后，poll_health 应自动回收进程和临时目录
                tmp_dir_last = session._tmp_dir.name
                time.sleep(0.3)
                session.poll_health()
                self.assertFalse(session.is_alive())
                self.assertFalse(os.path.exists(tmp_dir_last))
            finally:
                session.close()

            events = [json.loads(l) for l in counter_file.read_text().splitlines()]
            # 前 3 次读取共享同一个 pid 且仅 init 1 次；auth 变更重建第 2 个 pid；EOF 重连第 3 个 pid
            inits = [e for e in events if e["ev"] == "init"]
            self.assertEqual(len(inits), 3)
            pids = [e["pid"] for e in inits]
            self.assertEqual(len(set(pids)), 3)

    def test_schedule_throttle_and_post_completion_cooldown(self) -> None:
        # 1. 常态活跃期且库内为新鲜 live：普通活动事件不应把下次查询提前到 10s
        due = live_quota.compute_next_due(
            now=100.0,
            last_done=95.0,
            last_activity=100.0,
            current_next_due=125.0,
            urgent=False,
        )
        self.assertEqual(due, 125.0)

        # 2. 空闲期（原 next_due = 275s）突然恢复活跃，且距 last_done 已超 30s：应立刻拉取
        due_wake = live_quota.compute_next_due(
            now=140.0,
            last_done=95.0,
            last_activity=140.0,
            current_next_due=275.0,
            urgent=False,
        )
        self.assertLessEqual(due_wake, 140.0)

        # 3. 紧急补拉（rollout 额度变动）受完成时刻 last_done + EVENT_COOLDOWN 保护，
        # 即使上次慢查询耗了 24 秒刚在 100s 完成，102s 时也不会抢跑，必须等到 110s
        due_urgent = live_quota.compute_next_due(
            now=102.0,
            last_done=100.0,
            last_activity=102.0,
            current_next_due=130.0,
            urgent=True,
        )
        self.assertEqual(due_urgent, 110.0)

    def test_enrichment_creates_files_modified_index(self) -> None:
        db = sqlite3.connect(":memory:")
        db.executescript("""
            CREATE TABLE files (
                source TEXT PRIMARY KEY, size INTEGER NOT NULL, modified INTEGER NOT NULL,
                offset INTEGER NOT NULL, state TEXT NOT NULL
            );
            CREATE TABLE requests (
                request_key TEXT PRIMARY KEY, thread_id TEXT NOT NULL, session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL, ts REAL NOT NULL, day TEXT NOT NULL, model TEXT,
                input_tokens INTEGER NOT NULL, cached_input_tokens INTEGER NOT NULL,
                cache_write_input_tokens INTEGER NOT NULL, reasoning_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL, total_tokens INTEGER NOT NULL,
                cost_nanos INTEGER, long_context INTEGER, source_format TEXT NOT NULL
            );
            CREATE TABLE turns (
                thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, session_id TEXT NOT NULL,
                started REAL, ended REAL, duration_seconds REAL, first_token_ms INTEGER,
                status TEXT NOT NULL DEFAULT 'active', PRIMARY KEY (thread_id, turn_id)
            );
        """)
        enrichment.setup(db)
        idx = db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='files_modified'"
        ).fetchone()
        self.assertIsNotNone(idx)
        plan = " ".join(
            str(row[-1])
            for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT source FROM files WHERE modified >= 100 AND modified <= 200"
            ).fetchall()
        )
        self.assertIn("files_modified", plan)

    def test_enrichment_daily_speed_usage_backfill_and_triggers(self) -> None:
        db = sqlite3.connect(":memory:")
        db.executescript("""
            CREATE TABLE files (
                source TEXT PRIMARY KEY, size INTEGER NOT NULL, modified INTEGER NOT NULL,
                offset INTEGER NOT NULL, state TEXT NOT NULL
            );
            CREATE TABLE requests (
                request_key TEXT PRIMARY KEY, thread_id TEXT NOT NULL, session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL, ts REAL NOT NULL, day TEXT NOT NULL, model TEXT,
                input_tokens INTEGER NOT NULL, cached_input_tokens INTEGER NOT NULL,
                cache_write_input_tokens INTEGER NOT NULL, reasoning_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL, total_tokens INTEGER NOT NULL,
                cost_nanos INTEGER, long_context INTEGER, source_format TEXT NOT NULL
            );
            CREATE TABLE turns (
                thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, session_id TEXT NOT NULL,
                started REAL, ended REAL, duration_seconds REAL, first_token_ms INTEGER,
                status TEXT NOT NULL DEFAULT 'active', PRIMARY KEY (thread_id, turn_id)
            );
            CREATE TABLE thread_titles (
                thread_id TEXT PRIMARY KEY, title TEXT, updated_at REAL NOT NULL, source TEXT NOT NULL,
                automatic INTEGER NOT NULL DEFAULT 0,
                is_internal INTEGER GENERATED ALWAYS AS
                    (automatic OR lower(trim(coalesce(title,''))) = 'guardian review'
                     OR lower(trim(coalesce(title,''))) LIKE 'guardian review:%') STORED
            );
            CREATE TABLE request_timings(
                request_key TEXT PRIMARY KEY, thread_id TEXT NOT NULL, session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL, ts REAL NOT NULL, day TEXT NOT NULL,
                output_tokens INTEGER NOT NULL, stream_ms INTEGER NOT NULL,
                tool_ms INTEGER NOT NULL DEFAULT 0, sample_kind TEXT NOT NULL
            );
        """)
        # 预置老数据：主线程 t_main、子代理 t_sub、guardian review t_guard、未知标题 t_late
        db.executemany(
            "INSERT INTO thread_titles(thread_id, title, updated_at, source, automatic) VALUES(?,?,?,?,?)",
            [
                ("t_main", "主任务", 100.0, "index", 0),
                ("t_sub", None, 100.0, "metadata", 1),
                ("t_guard", "Guardian Review: check", 100.0, "index", 0),
            ],
        )
        db.executemany(
            "INSERT INTO request_timings VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                ("k1", "t_main", "t_main", "u1", 101.0, "2026-12-25", 100, 2000, 0, "stream"),
                ("k2", "t_sub", "t_main", "u2", 102.0, "2026-12-25", 500, 5000, 0, "stream"),
                ("k3", "t_guard", "t_main", "u3", 103.0, "2026-12-25", 300, 3000, 0, "stream"),
                ("k4", "t_late", "t_late", "u4", 104.0, "2026-12-26", 200, 4000, 0, "stream"),
            ],
        )

        def assert_matches_ground_truth() -> None:
            expected = db.execute("""
                SELECT rt.day, SUM(rt.output_tokens), SUM(rt.stream_ms), COUNT(*)
                FROM request_timings rt
                LEFT JOIN thread_titles n ON n.thread_id = rt.thread_id
                WHERE COALESCE(n.is_internal, 0) = 0
                GROUP BY rt.day ORDER BY rt.day
            """).fetchall()
            actual = db.execute(
                "SELECT day, output_tokens, stream_ms, samples FROM daily_speed_usage ORDER BY day"
            ).fetchall()
            self.assertEqual(actual, expected)

        # 1. 首次建表回填与幂等重复调用
        enrichment.setup(db)
        assert_matches_ground_truth()
        enrichment.setup(db)
        assert_matches_ground_truth()

        # 2. 增量插入主线程与内部线程样本
        db.executemany(
            "INSERT INTO request_timings VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                ("k5", "t_main", "t_main", "u5", 200.0, "2026-12-25", 50, 1000, 0, "stream"),
                ("k6", "t_sub", "t_main", "u6", 201.0, "2026-12-25", 999, 9999, 0, "stream"),
            ],
        )
        assert_matches_ground_truth()

        # 3. 延迟插入 thread_titles 将 t_late 标为内部线程，应扣减并清除 2026-12-26 空行
        db.execute(
            "INSERT INTO thread_titles(thread_id, title, updated_at, source, automatic) VALUES('t_late', NULL, 205.0, 'metadata', 1)"
        )
        assert_matches_ground_truth()

        # 4. UPDATE 将 t_main 改成 guardian review，再改回普通标题
        db.execute("UPDATE thread_titles SET title='Guardian Review' WHERE thread_id='t_main'")
        assert_matches_ground_truth()
        db.execute("UPDATE thread_titles SET title='普通任务' WHERE thread_id='t_main'")
        assert_matches_ground_truth()


class TestHardeningUpgrade(unittest.TestCase):
    """全面体检加固测试：保活断连透明自愈、残留全表扫索引与 metrics-events 句柄裁剪。"""

    def test_persistent_session_auto_recovers_on_keepalive_error_401_and_partial_frame(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fake-recover-") as tmp:
            state_file = Path(tmp) / "state.json"
            state_file.write_text(json.dumps({"starts": 0}), encoding="utf-8")
            fake_bin = _make_fake_codex(
                Path(tmp),
                "fake_codex_recover",
                "import json, sys\n"
                f"sf = {str(state_file)!r}\n"
                "st = json.loads(open(sf).read())\n"
                "st['starts'] += 1\n"
                "gen = st['starts']\n"
                "open(sf, 'w').write(json.dumps(st))\n"
                "reads = 0\n"
                "while True:\n"
                "    line = sys.stdin.readline()\n"
                "    if not line:\n"
                "        break\n"
                "    msg = json.loads(line)\n"
                "    mid = msg.get('id')\n"
                "    method = msg.get('method')\n"
                "    if method == 'initialize':\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{}}), flush=True)\n"
                "    elif method == 'account/rateLimits/read':\n"
                "        reads += 1\n"
                "        if gen == 1 and reads == 2:\n"
                "            # 模拟 Keep-Alive 断开导致复用连接报网络错误\n"
                "            print(json.dumps({'jsonrpc':'2.0','id':mid,'error':{'code':-32000,'message':'error sending request for url (https://chatgpt.com/backend-api/wham/usage)'}}), flush=True)\n"
                "        elif gen == 2 and reads == 2:\n"
                "            # 模拟复用连接内存态 token 过期报 401\n"
                "            print(json.dumps({'jsonrpc':'2.0','id':mid,'error':{'code':-32000,'message':'HTTP 401 Unauthorized'}}), flush=True)\n"
                "        elif gen == 3 and reads == 2:\n"
                "            # 模拟 429 限流：不得盲目重建重试\n"
                "            print(json.dumps({'jsonrpc':'2.0','id':mid,'error':{'code':-32000,'message':'HTTP 429 Too Many Requests'}}), flush=True)\n"
                "        else:\n"
                "            snap = {'limitId':'codex','primary':{'usedPercent':20+gen,'windowDurationMins':10080,'resetsAt':1798860807}}\n"
                "            print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'ordinaryUsageAllowed':True,'rateLimits':snap,'rateLimitsByLimitId':{'codex':snap}}}), flush=True)\n",
            )

            session = live_quota.LiveSession(binary_finder=lambda: fake_bin)
            try:
                # gen=1 第 1 次成功
                r1 = session.fetch(timeout=10.0)
                self.assertEqual(r1["rateLimits"]["primary"]["usedPercent"], 21)
                # gen=1 第 2 次复用遇网络断连 -> 自动重建为 gen=2 并无感返回成功
                r2 = session.fetch(timeout=10.0)
                self.assertEqual(r2["rateLimits"]["primary"]["usedPercent"], 22)
                self.assertTrue(session.last_recovered)
                # gen=2 第 2 次复用遇 401 -> 自动重建为 gen=3 并无感返回成功
                r3 = session.fetch(timeout=10.0)
                self.assertEqual(r3["rateLimits"]["primary"]["usedPercent"], 23)
                self.assertTrue(session.last_recovered)
                # gen=3 第 2 次复用遇 429 -> 必须直接抛出限流错误，不得盲目重建
                with self.assertRaises(live_quota.QuotaError) as ctx:
                    session.fetch(timeout=10.0)
                self.assertIn("429", live_quota.safe_error(ctx.exception))
                self.assertEqual(json.loads(state_file.read_text())["starts"], 3)

                # 半帧残留保护：待机缓冲若含未闭合半行，_drain_notifications 应判失效触发重建
                r4 = session.fetch(timeout=10.0)
                self.assertEqual(r4["rateLimits"]["primary"]["usedPercent"], 24)
                session._buf.extend(b'{"jsonrpc":"2.0","method":"partial')
                self.assertFalse(session._drain_notifications())
            finally:
                session.close()

    def test_enrichment_creates_active_roots_indexes(self) -> None:
        db = sqlite3.connect(":memory:")
        db.executescript("""
            CREATE TABLE files (
                source TEXT PRIMARY KEY, size INTEGER NOT NULL, modified INTEGER NOT NULL,
                offset INTEGER NOT NULL, state TEXT NOT NULL
            );
            CREATE TABLE requests (
                request_key TEXT PRIMARY KEY, thread_id TEXT NOT NULL, session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL, ts REAL NOT NULL, day TEXT NOT NULL, model TEXT,
                input_tokens INTEGER NOT NULL, cached_input_tokens INTEGER NOT NULL,
                cache_write_input_tokens INTEGER NOT NULL, reasoning_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL, total_tokens INTEGER NOT NULL,
                cost_nanos INTEGER, long_context INTEGER, source_format TEXT NOT NULL
            );
            CREATE TABLE turns (
                thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, session_id TEXT NOT NULL,
                started REAL, ended REAL, duration_seconds REAL, first_token_ms INTEGER,
                status TEXT NOT NULL DEFAULT 'active', PRIMARY KEY (thread_id, turn_id)
            );
            CREATE TABLE thread_titles (
                thread_id TEXT PRIMARY KEY, title TEXT, updated_at REAL NOT NULL, source TEXT NOT NULL,
                automatic INTEGER NOT NULL DEFAULT 0,
                is_internal INTEGER GENERATED ALWAYS AS
                    (automatic OR lower(trim(coalesce(title,''))) = 'guardian review'
                     OR lower(trim(coalesce(title,''))) LIKE 'guardian review:%') STORED
            );
        """)
        enrichment.setup(db)
        names = {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        self.assertTrue({"turns_active", "turns_ended", "thread_activity_ts"}.issubset(names))

        plan_active = " ".join(
            str(r[-1]) for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT thread_id FROM turns WHERE started <= 1000 AND status='active' AND ended IS NULL"
            )
        )
        plan_ended = " ".join(
            str(r[-1]) for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT thread_id FROM turns WHERE ended > 500"
            )
        )
        plan_pulse = " ".join(
            str(r[-1]) for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT session_id FROM thread_activity WHERE last_event_ts >= 100 AND last_event_ts <= 200"
            )
        )
        self.assertIn("turns_active", plan_active)
        self.assertIn("turns_ended", plan_ended)
        self.assertIn("thread_activity_ts", plan_pulse)

    @unittest.skipUnless(sys.platform == "darwin", "metrics-events 为 macOS 原生 FSEvents/kqueue 监听器")
    def test_metrics_events_skips_zst_archived_and_stale_vnodes(self) -> None:
        helper = MODULE_DIR / "metrics-events"
        if not helper.is_file():
            self.skipTest("未编译 core/metrics-events，跳过本地 FSEvents 验证")
        with tempfile.TemporaryDirectory(prefix="test-events-") as tmp:
            base = Path(tmp)
            s_cur = base / "sessions" / "2026" / "12" / "26"
            s_old = base / "sessions" / "2026" / "12" / "20"
            arch = base / "archived_sessions"
            s_cur.mkdir(parents=True)
            s_old.mkdir(parents=True)
            arch.mkdir(parents=True)

            active_f = s_cur / "rollout-active.jsonl"
            stale_f = s_old / "rollout-stale.jsonl"
            zst_f = s_old / "rollout-old.jsonl.zst"
            arch_f = arch / "rollout-archived.jsonl"
            idx_f = base / "session_index.jsonl"

            for f in (active_f, stale_f, zst_f, arch_f, idx_f):
                f.write_text("{}\n", encoding="utf-8")
            # 将 stale_f 修改时间设为 3 天前，验证不常驻占用单文件 vnode fd
            old_ts = time.time() - 3 * 86400
            os.utime(stale_f, (old_ts, old_ts))

            proc = subprocess.Popen(
                [str(helper), str(base / "sessions"), str(arch), str(idx_f)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
            )
            try:
                os.set_blocking(proc.stdout.fileno(), False)
                # 等待初始化完成的空帧 '\0'
                import select
                got_init = False
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and not got_init:
                    rd, _, _ = select.select([proc.stdout], [], [], 0.1)
                    if rd:
                        data = os.read(proc.stdout.fileno(), 4096)
                        if b"\x00" in data:
                            got_init = True
                self.assertTrue(got_init, "metrics-events 未发出初始化完成帧")

                open_files = subprocess.check_output(
                    ["lsof", "-Fn", "-p", str(proc.pid)], text=True, stderr=subprocess.DEVNULL
                )
                self.assertIn("rollout-active.jsonl", open_files)
                self.assertIn("session_index.jsonl", open_files)
                self.assertNotIn("rollout-old.jsonl.zst", open_files)
                self.assertNotIn("rollout-archived.jsonl", open_files)
                self.assertNotIn("rollout-stale.jsonl", open_files)

                # 验证活跃文件写入立即被捕获
                with open(active_f, "a", encoding="utf-8") as fh:
                    fh.write('{"step":1}\n')
                buf = bytearray()
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl and b"rollout-active.jsonl" not in buf:
                    rd, _, _ = select.select([proc.stdout], [], [], 0.1)
                    if rd:
                        buf.extend(os.read(proc.stdout.fileno(), 65536))
                self.assertIn(b"rollout-active.jsonl", buf)
            finally:
                for pipe in (proc.stdin, proc.stdout):
                    if pipe:
                        try:
                            pipe.close()
                        except OSError:
                            pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    def test_live_session_preserves_rpc_timeout_instead_of_oserror_classification(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-timeout-cls-") as tmp:
            base = Path(tmp)
            hang_read = _make_fake_codex(
                base,
                "fake-codex-hang-read",
                "import json, sys, time\n"
                "reads = 0\n"
                "while True:\n"
                "    line = sys.stdin.readline()\n"
                "    if not line:\n"
                "        break\n"
                "    msg = json.loads(line)\n"
                "    if msg.get('method') == 'initialize':\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'ok':True}}), flush=True)\n"
                "    elif msg.get('method') == 'account/rateLimits/read':\n"
                "        reads += 1\n"
                "        if reads == 1:\n"
                "            snap = {'limitId':'codex','primary':{'usedPercent':10,'windowDurationMins':10080,'resetsAt':1798860807}}\n"
                "            print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'ordinaryUsageAllowed':True,'rateLimits':snap,'rateLimitsByLimitId':{'codex':snap}}}), flush=True)\n"
                "        else:\n"
                "            time.sleep(5.0)\n",
            )

            hang_init = _make_fake_codex(
                base,
                "fake-codex-hang-init",
                "import time\n"
                "time.sleep(5.0)\n",
            )

            # 先正常握手并完成第 1 次读取，第 2 次在复用会话上超时，彻底消除冷启动抖动
            s_read = live_quota.LiveSession(binary_finder=lambda: hang_read)
            try:
                s_read.fetch(timeout=5.0)
                with self.assertRaises(live_quota.RpcTimeoutError) as ctx_read:
                    s_read.fetch(timeout=0.45)
                self.assertEqual(live_quota.safe_error(ctx_read.exception), "额度接口响应超时")
            finally:
                s_read.close()

            s_init = live_quota.LiveSession(binary_finder=lambda: hang_init)
            try:
                with self.assertRaises(live_quota.RpcTimeoutError) as ctx_init:
                    s_init.fetch(timeout=0.35)
                self.assertEqual(live_quota.safe_error(ctx_init.exception), "额度服务启动超时")
            finally:
                s_init.close()

            # 真正的底层 OSError（如二进制不存在）仍应映射为“额度服务启动或通信失败”
            s_missing = live_quota.LiveSession(binary_finder=lambda: str(base / "nonexistent-codex"))
            try:
                with self.assertRaises(live_quota.QuotaError) as ctx_os:
                    s_missing.fetch(timeout=1.0)
                self.assertNotIsInstance(ctx_os.exception, live_quota.RpcTimeoutError)
                self.assertEqual(live_quota.safe_error(ctx_os.exception), "额度服务启动或通信失败")
            finally:
                s_missing.close()

    def test_detect_system_wake_distinguishes_sleep_from_ntp_and_clock_rollback(self) -> None:
        # 正常流逝
        self.assertFalse(live_quota.detect_system_wake(1000.0, 1002.0, 50.0, 52.0))
        # 小幅 NTP 向前校时（差值 4 秒 < 阈值）
        self.assertFalse(live_quota.detect_system_wake(1000.0, 1006.0, 50.0, 52.0))
        # 合盖休眠 60 秒后唤醒（wall 前进 62s，mono 仅前进 2s）
        self.assertTrue(live_quota.detect_system_wake(1000.0, 1062.0, 50.0, 52.0))
        # 系统墙钟向后回拨：不得误判为休眠唤醒
        self.assertFalse(live_quota.detect_system_wake(1000.0, 940.0, 50.0, 52.0))

    def test_run_loop_resets_backoff_and_rebuilds_session_after_system_wake(self) -> None:
        # 使用可控虚拟时钟验证：DarkWake 攒出长退避后，检测到休眠唤醒应关闭旧会话、重置退避并快速恢复；
        # 但若上次失败是 429 限流，则不得在唤醒时强制穿透 429 退避窗。
        with tempfile.TemporaryDirectory(prefix="test-wake-loop-") as tmp:
            folder = Path(tmp)
            db = sqlite3.connect(folder / "metrics.sqlite3")
            live_quota.setup(db)
            db.close()

            stop_event = threading.Event()
            wakeup_event = threading.Event()
            mono_now = [100.0]
            wall_now = [1_700_000_000.0]
            calls: list[dict] = []
            closed_sessions = [0]

            class FakeSession:
                def __init__(self):
                    self.last_reused = False
                    self.last_recovered = False

                def poll_health(self):
                    pass

                def close(self):
                    closed_sessions[0] += 1

            def fake_wait(timeout=None):
                step = min(timeout or 0.05, 1.0)
                mono_now[0] += step
                wall_now[0] += step
                # 在第 1 次失败后模拟系统休眠 90 秒（wall 多走 90s，mono 不变）
                if len(calls) == 1 and mono_now[0] >= 102.0 and wall_now[0] < 1_700_000_050.0:
                    wall_now[0] += 90.0
                if len(calls) >= 2 or mono_now[0] > 140.0:
                    stop_event.set()
                return stop_event.is_set()

            def fake_sync_once(folder_arg, *, force=False, backoff=30.0, **kwargs):
                calls.append({"mono": mono_now[0], "force": force, "backoff": backoff})
                if len(calls) == 1:
                    return live_quota.SyncResult("failed", True, "额度接口网络连接失败", delay=120.0)
                return live_quota.SyncResult("updated", True)

            stop_event.wait = fake_wait  # type: ignore[method-assign]
            with mock.patch.object(live_quota.time, "monotonic", side_effect=lambda: mono_now[0]), \
                 mock.patch.object(live_quota.time, "time", side_effect=lambda: wall_now[0]), \
                 mock.patch.object(live_quota, "LiveSession", FakeSession), \
                 mock.patch.object(live_quota, "sync_once", side_effect=fake_sync_once), \
                 mock.patch.object(live_quota, "skydive_fingerprint", return_value=()):
                live_quota.run_loop(folder, lambda: None, stop_event, wakeup_event, logger=None)

            self.assertEqual(len(calls), 2, f"休眠唤醒后应提前恢复重试而不是傻等 120s，实际 calls={calls}")
            # 第 2 次调用应在唤醒缓冲（约 5s）后即触发，远小于原本 120s 退避，且传入 force=True 穿透旧库退避
            self.assertLess(calls[1]["mono"] - calls[0]["mono"], 20.0)
            self.assertTrue(calls[1]["force"])
            self.assertEqual(calls[1]["backoff"], live_quota.POLL_INTERVAL)
            self.assertGreaterEqual(closed_sessions[0], 1)

    def test_run_loop_does_not_bypass_429_backoff_on_system_wake(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-wake-429-") as tmp:
            folder = Path(tmp)
            db = sqlite3.connect(folder / "metrics.sqlite3")
            live_quota.setup(db)
            db.close()

            stop_event = threading.Event()
            wakeup_event = threading.Event()
            mono_now = [100.0]
            wall_now = [1_700_000_000.0]
            calls: list[dict] = []

            class FakeSession:
                last_reused = False
                last_recovered = False
                def poll_health(self): pass
                def close(self): pass

            def fake_wait(timeout=None):
                step = min(timeout or 0.05, 1.0)
                mono_now[0] += step
                wall_now[0] += step
                if len(calls) == 1 and mono_now[0] >= 102.0 and wall_now[0] < 1_700_000_050.0:
                    wall_now[0] += 90.0
                if mono_now[0] >= 120.0:
                    stop_event.set()
                return stop_event.is_set()

            def fake_sync_once(folder_arg, *, force=False, backoff=30.0, **kwargs):
                calls.append({"mono": mono_now[0], "force": force, "backoff": backoff})
                return live_quota.SyncResult("failed", True, "额度接口触发限流（429）", delay=60.0)

            stop_event.wait = fake_wait  # type: ignore[method-assign]
            with mock.patch.object(live_quota.time, "monotonic", side_effect=lambda: mono_now[0]), \
                 mock.patch.object(live_quota.time, "time", side_effect=lambda: wall_now[0]), \
                 mock.patch.object(live_quota, "LiveSession", FakeSession), \
                 mock.patch.object(live_quota, "sync_once", side_effect=fake_sync_once), \
                 mock.patch.object(live_quota, "skydive_fingerprint", return_value=()):
                live_quota.run_loop(folder, lambda: None, stop_event, wakeup_event, logger=None)

            # 在 60s 限流窗口内（100s -> 120s），即便发生了休眠唤醒也不得提前穿透重试 429
            self.assertEqual(len(calls), 1, f"429 限流期间唤醒不应提前穿透重试，实际 calls={calls}")


if __name__ == "__main__":
    unittest.main()
