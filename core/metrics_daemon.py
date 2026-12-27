"""跨平台常驻采集守护进程：事件触发增量扫描、实时额度巡检以及五分钟兜底核对。"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sqlite3
import threading
import time

from platform_compat import (
    create_fs_watcher,
    install_termination_handler,
    notify_ledger_changed,
    open_lock_fd,
    try_lock_fd,
    unlock_fd,
)


def changed() -> None:
    """通知桌面端前端账本已变更。"""
    notify_ledger_changed()


def running(folder: Path) -> bool:
    """检查当前目录下是否已有采集守护进程正在持锁运行。"""
    lock_path = folder / "daemon.lock"
    if not lock_path.exists():
        return False
    try:
        fd = open_lock_fd(lock_path)
    except OSError:
        return False
    try:
        if try_lock_fd(fd, exclusive=False):
            unlock_fd(fd)
            return False
        return True
    except OSError:
        return False
    finally:
        import os
        try:
            os.close(fd)
        except OSError:
            pass


def serve(db, home: Path, folder: Path, rates, collect, live_quota=None) -> int:
    """运行常驻采集与实时额度同步主循环（跨 macOS / Windows / Linux）。"""
    import os

    logger = logging.getLogger("codexmetrics")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = RotatingFileHandler(folder / "daemon.log", maxBytes=1048576, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)

    lock_fd = open_lock_fd(folder / "daemon.lock")
    try:
        if not try_lock_fd(lock_fd, exclusive=True):
            return 0
        stop_event = threading.Event()
        wakeup_event = threading.Event()
        quota_thread = None
        restart_after = 0.0

        def terminate() -> None:
            stop_event.set()
            wakeup_event.set()
            raise SystemExit(0)

        install_termination_handler(terminate)

        def worker() -> None:
            try:
                live_quota.run_loop(folder, changed, stop_event, wakeup_event, logger)
            except Exception as exc:
                logger.error("额度线程退出：%s", live_quota.safe_error(exc))

        def supervise() -> None:
            nonlocal quota_thread, restart_after
            if live_quota is None or stop_event.is_set():
                return
            if quota_thread is not None and quota_thread.is_alive():
                return
            now = time.monotonic()
            if now < restart_after:
                return
            restart_after = now + 10
            if quota_thread is not None:
                logger.warning("额度线程已退出，正在恢复")
            quota_thread = threading.Thread(target=worker, name="live-quota")
            try:
                quota_thread.start()
            except RuntimeError:
                logger.error("额度线程启动失败，稍后重试")

        roots = [home / "sessions", home / "archived_sessions"]
        index = home / "session_index.jsonl"
        helper = Path(__file__).with_name("metrics-events")
        watcher = create_fs_watcher(home, roots, index, helper_path=helper)
        try:
            deadline = time.monotonic() + 300
            while not stop_event.is_set():
                supervise()
                wait_sec = max(0.1, min(10.0, deadline - time.monotonic()))
                event_full, paths = watcher.wait_events(wait_sec)
                supervise()
                full = event_full or (time.monotonic() >= deadline)
                if full or paths:
                    try:
                        updated, failed = collect(db, home, folder, rates, None if full else paths)
                    except (TimeoutError, sqlite3.OperationalError) as exc:
                        if isinstance(exc, sqlite3.OperationalError) and (
                            getattr(exc, "sqlite_errorcode", 0) & 255
                        ) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                            raise
                        logger.warning("采集锁或数据库忙，稍后重新核对")
                        deadline = time.monotonic() + 5
                        continue
                    if updated:
                        changed()
                        wakeup_event.set()
                    if failed:
                        logger.warning("读取失败 %d 个文件，将重新核对", failed)
                if full:
                    try:
                        # 五分钟兜底后执行非阻塞 WAL 整理，防止 WAL 长期膨胀拖慢前台只读连接。
                        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    except sqlite3.Error:
                        pass
                    deadline = time.monotonic() + 300
        except Exception:
            logger.error("采集器异常退出")
            raise
        finally:
            stop_event.set()
            wakeup_event.set()
            watcher.close()
            if quota_thread is not None and quota_thread.ident is not None:
                quota_thread.join()
    finally:
        try:
            unlock_fd(lock_fd)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass
    return 0
