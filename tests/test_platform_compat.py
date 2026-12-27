"""platform_compat 与跨平台 CLI 端到端回归测试（兼容 macOS / Linux / Windows）。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
CORE_DIR = ROOT_DIR / "core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

import platform_compat
import zstd_rollout


class TestPlatformCompat(unittest.TestCase):
    """验证文件锁、定长读写、安全打开、管道桥接与时区在当前平台的正确性。"""

    def test_exclusive_and_shared_lock_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-lock-") as tmp:
            lock_file = Path(tmp) / "sample.lock"
            fd1 = platform_compat.open_lock_fd(lock_file)
            fd2 = platform_compat.open_lock_fd(lock_file)
            try:
                self.assertTrue(platform_compat.try_lock_fd(fd1, exclusive=True))
                # 另一句柄尝试非阻塞加锁应立即返回 False
                self.assertFalse(platform_compat.try_lock_fd(fd2, exclusive=True))
                self.assertFalse(platform_compat.try_lock_fd(fd2, exclusive=False))
                platform_compat.unlock_fd(fd1)
                self.assertTrue(platform_compat.try_lock_fd(fd2, exclusive=False))
                platform_compat.unlock_fd(fd2)
            finally:
                os.close(fd1)
                os.close(fd2)

    def test_pread_and_pwrite_fixed_offset(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-rw-") as tmp:
            state_file = Path(tmp) / "quota.state"
            fd = platform_compat.open_lock_fd(state_file)
            try:
                payload = b"P123.45".ljust(32)
                self.assertEqual(platform_compat.pwrite_at(fd, payload, 0), 32)
                self.assertEqual(platform_compat.pread_at(fd, 32, 0), payload)
                # 覆盖写入短内容仍保持定长 32 字节
                payload2 = b"C".ljust(32)
                self.assertEqual(platform_compat.pwrite_at(fd, payload2, 0), 32)
                self.assertEqual(platform_compat.pread_at(fd, 32, 0).rstrip(), b"C")
            finally:
                os.close(fd)

    def test_display_zone_and_zstd_detection(self) -> None:
        tz = platform_compat.get_display_zone()
        self.assertIsNotNone(tz)
        backend, _ = zstd_rollout.detect_zstd_backend()
        self.assertIn(backend, ("zstd_cli", "zstandard", "node", "none"))

    def test_zstd_detection_falls_back_beyond_minimal_path(self) -> None:
        """验证 LaunchAgent 极简 PATH 环境下仍能通过环境变量或常见目录找到解压后端。"""
        with tempfile.TemporaryDirectory(prefix="test-zstd-env-") as tmp:
            fake_tool = Path(tmp) / ("zstd.exe" if platform_compat.IS_WINDOWS else "zstd")
            fake_tool.write_text("", encoding="utf-8")
            old_env = os.environ.get("CODEX_METRICS_ZSTD")
            os.environ["CODEX_METRICS_ZSTD"] = str(fake_tool)
            try:
                backend, path = zstd_rollout.detect_zstd_backend()
                self.assertEqual(backend, "zstd_cli")
                self.assertEqual(path, str(fake_tool))
            finally:
                if old_env is None:
                    os.environ.pop("CODEX_METRICS_ZSTD", None)
                else:
                    os.environ["CODEX_METRICS_ZSTD"] = old_env

    def test_pipe_reader_reads_chunks_and_eof(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdout.write('hello\\nworld\\n'); sys.stdout.flush()"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            **platform_compat.hidden_popen_kwargs(),
        )
        reader = platform_compat.PipeReader(proc.stdout)
        buf = bytearray()
        try:
            for _ in range(50):
                chunk = reader.read_chunk(0.2)
                if chunk is None:
                    break
                buf.extend(chunk)
        finally:
            reader.close()
            if proc.stdout:
                proc.stdout.close()
            proc.wait(timeout=3)
        self.assertEqual(buf.replace(b"\r\n", b"\n"), b"hello\nworld\n")

    def test_cli_collect_end_to_end_on_sample_rollout(self) -> None:
        """端到端验证 core/codex-metrics collect 能正常建库、采集 rollout 并汇总 today。"""
        with tempfile.TemporaryDirectory(prefix="test-cli-e2e-") as tmp:
            codex_home = Path(tmp) / "codex_home"
            sessions = codex_home / "sessions" / "2026" / "12" / "27"
            sessions.mkdir(parents=True)
            metrics_dir = Path(tmp) / "metrics_dir"

            thread_id = "01a2b60e-4e0b-7b51-84b4-47e7ed6739c3"
            turn_id = "01a2b62e-3663-7073-83bb-54f39707995c"
            rollout = sessions / f"rollout-2026-12-27T10-00-00-{thread_id}.jsonl"
            records = [
                {
                    "timestamp": "2026-12-27T02:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": thread_id, "thread_id": thread_id, "session_id": thread_id},
                },
                {
                    "timestamp": "2026-12-27T02:00:01Z",
                    "type": "event_msg",
                    "payload": {"type": "turn_started", "turn_id": turn_id},
                },
                {
                    "timestamp": "2026-12-27T02:00:02Z",
                    "type": "turn_context",
                    "payload": {"turn_id": turn_id, "model": "gpt-6.3-astra"},
                },
                {
                    "timestamp": "2026-12-27T02:00:05Z",
                    "type": "token_usage_record",
                    "payload": {
                        "thread_id": thread_id,
                        "session_id": thread_id,
                        "turn_id": turn_id,
                        "model": "gpt-6.3-astra",
                        "response_id": "resp_test_001",
                        "usage": {
                            "input_tokens": 1000,
                            "cached_input_tokens": 800,
                            "cache_write_input_tokens": 0,
                            "reasoning_output_tokens": 100,
                            "output_tokens": 200,
                            "total_tokens": 1200,
                        },
                    },
                },
                {
                    "timestamp": "2026-12-27T02:00:06Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "limit_id": "codex",
                            "plan_type": "prolite",
                            "primary": {
                                "used_percent": 18,
                                "window_minutes": 10080,
                                "resets_at": 1798946223,
                            },
                        },
                    },
                },
            ]
            rollout.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(CORE_DIR / "codex-metrics"),
                    "--codex-home", str(codex_home),
                    "--metrics-dir", str(metrics_dir),
                    "collect",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr} stdout={proc.stdout}")

            db = sqlite3.connect(metrics_dir / "metrics.sqlite3")
            try:
                req_row = db.execute("SELECT total_tokens, output_tokens, model FROM requests").fetchone()
                self.assertEqual(req_row, (1200, 200, "gpt-6.3-astra"))
                rl_row = db.execute(
                    "SELECT remaining_percent, used_percent, plan_type FROM rate_limits_latest WHERE slot='primary'"
                ).fetchone()
                self.assertEqual(rl_row, (82, 18.0, "prolite"))
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
