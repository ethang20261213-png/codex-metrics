"""macOS / Linux / Windows 统一平台适配层（零第三方依赖）。

负责屏蔽各操作系统在文件锁、安全打开、定长位置读写、子进程防黑框、
跨进程变更通知、目录文件监听与本地时区方面的底层差异。
"""
from __future__ import annotations

import ctypes
import os
import queue
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"

if not IS_WINDOWS:
    import fcntl
    import selectors
else:
    import msvcrt

# Windows 跨进程账本变更命名事件（与 WPF 托盘端保持一致）
WINDOWS_LEDGER_EVENT_NAME = "Local\\CodexMetricsLedgerChangedV3"
# macOS Darwin notify_post 通知名（与 Swift 菜单栏端保持一致）
MACOS_LEDGER_NOTIFY_NAME = b"local.codexmetrics.ledger-changed.v3"

# Windows Win32 常量定义
_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_EVENT_MODIFY_STATE = 0x0002
_FILE_LIST_DIRECTORY = 0x0001
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
_FILE_NOTIFY_CHANGE_DIR_NAME = 0x00000002
_FILE_NOTIFY_CHANGE_SIZE = 0x00000008
_FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


if IS_WINDOWS:
    class _OverlappedOffset(ctypes.Structure):
        _fields_ = [("Offset", ctypes.c_uint32), ("OffsetHigh", ctypes.c_uint32)]

    class _OverlappedUnion(ctypes.Union):
        _fields_ = [("s", _OverlappedOffset), ("Pointer", ctypes.c_void_p)]

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("u", _OverlappedUnion),
            ("hEvent", ctypes.c_void_p),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = ctypes.c_int
    _kernel32.UnlockFileEx.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = ctypes.c_int
    _kernel32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    _kernel32.OpenEventW.restype = ctypes.c_void_p
    _kernel32.SetEvent.argtypes = [ctypes.c_void_p]
    _kernel32.SetEvent.restype = ctypes.c_int
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = ctypes.c_int
    _kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    _kernel32.CreateFileW.restype = ctypes.c_void_p
    _kernel32.ReadDirectoryChangesW.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
        ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    _kernel32.ReadDirectoryChangesW.restype = ctypes.c_int
    _kernel32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _kernel32.CancelIoEx.restype = ctypes.c_int


_MACOS_NOTIFY = None
if IS_MACOS:
    try:
        _MACOS_NOTIFY = ctypes.CDLL("/usr/lib/libSystem.B.dylib").notify_post
    except OSError:
        _MACOS_NOTIFY = None


def get_display_zone() -> tzinfo:
    """获取日期切分与展示时区：优先环境变量，其次系统本地时区，安全兼容无 tzdata 的 Windows。"""
    configured = os.environ.get("CODEX_METRICS_TZ", "").strip()
    if configured:
        try:
            return ZoneInfo(configured)
        except ZoneInfoNotFoundError:
            pass
    local_tz = datetime.now().astimezone().tzinfo
    if local_tz is not None:
        return local_tz
    try:
        return ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone().tzinfo  # type: ignore[return-value]


def default_codex_home() -> Path:
    """定位官方 Codex 数据目录，支持 CODEX_HOME 环境变量覆盖。"""
    env_home = os.environ.get("CODEX_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".codex"


def apply_private_umask() -> None:
    """在 POSIX 系统上收紧默认新建文件权限为 0600/0700。"""
    if not IS_WINDOWS:
        os.umask(0o077)


def hidden_popen_kwargs() -> dict:
    """在 Windows 下附加 CREATE_NO_WINDOW 防止后台调用子进程时弹出控制台黑框。"""
    if IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def build_command_argv(executable: str, args: list[str]) -> list[str]:
    """构建跨平台子进程命令参数（Windows 上自动兼容 .cmd/.bat 包装脚本）。"""
    if IS_WINDOWS and executable.lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/d", "/c", executable, *args]
    return [executable, *args]


def find_codex_binary() -> str | None:
    """跨平台查找官方 codex 可执行文件（优先桌面端内置路径，其次环境变量 PATH）。"""
    candidates: list[str] = []
    env_override = os.environ.get("CODEX_BIN", "").strip()
    if env_override:
        candidates.append(env_override)

    if IS_MACOS:
        candidates.extend([
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            "/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
            "/Applications/Codex.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            "/opt/homebrew/bin/codex",
            "/usr/local/bin/codex",
            str(Path.home() / ".local" / "bin" / "codex"),
        ])
    elif IS_WINDOWS:
        local_app = os.environ.get("LOCALAPPDATA", "")
        roaming_app = os.environ.get("APPDATA", "")
        prog_files = os.environ.get("ProgramFiles", "")
        for base in (local_app, prog_files):
            if not base:
                continue
            candidates.extend([
                os.path.join(base, "Programs", "ChatGPT", "resources", "codex-cli", "codex.exe"),
                os.path.join(base, "Programs", "Codex", "resources", "codex-cli", "codex.exe"),
                os.path.join(base, "OpenAI", "Codex", "codex.exe"),
            ])
        if roaming_app:
            candidates.extend([
                os.path.join(roaming_app, "npm", "codex.cmd"),
                os.path.join(roaming_app, "npm", "codex.exe"),
            ])

    for candidate in candidates:
        if os.path.isfile(candidate) and (IS_WINDOWS or os.access(candidate, os.X_OK)):
            return candidate

    for name in (("codex.exe", "codex.cmd", "codex") if IS_WINDOWS else ("codex",)):
        found = shutil.which(name)
        if found:
            return found
    return None


def open_readonly_nofollow(path: Path) -> int:
    """以只读二进制方式安全打开常规文件，拒绝跟随符号链接。"""
    if IS_WINDOWS:
        if path.is_symlink():
            raise OSError("拒绝打开符号链接文件")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        return os.open(path, flags)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    return os.open(path, flags)


def open_lock_fd(path: Path) -> int:
    """安全打开或创建锁文件，拒绝符号链接并在 POSIX 限制权限为 0600。"""
    if IS_WINDOWS:
        if path.exists() and path.is_symlink():
            raise OSError("锁文件不能是符号链接")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        return os.open(path, flags, 0o600)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags, 0o600)


def try_lock_fd(fd: int, *, exclusive: bool = True) -> bool:
    """尝试对文件描述符加非阻塞锁（支持排他锁与共享锁），已占用时返回 False。"""
    if not IS_WINDOWS:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    handle = msvcrt.get_osfhandle(fd)
    ov = _OVERLAPPED()
    flags = _LOCKFILE_FAIL_IMMEDIATELY | (_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0)
    ok = _kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(ov))
    if ok:
        return True
    err = ctypes.get_last_error()
    # ERROR_LOCK_VIOLATION (33) 或 ERROR_IO_PENDING (997) 表示锁已被占用
    if err in (33, 997):
        return False
    raise ctypes.WinError(err)


def unlock_fd(fd: int) -> None:
    """释放文件描述符上的文件锁。"""
    if not IS_WINDOWS:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    handle = msvcrt.get_osfhandle(fd)
    ov = _OVERLAPPED()
    _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))


def pread_at(fd: int, size: int, offset: int) -> bytes:
    """从指定偏移读取定长字节，跨平台兼容无 os.pread 的 Windows。"""
    if hasattr(os, "pread"):
        return os.pread(fd, size, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def pwrite_at(fd: int, data: bytes, offset: int) -> int:
    """向指定偏移写入字节，跨平台兼容无 os.pwrite 的 Windows。"""
    if hasattr(os, "pwrite"):
        return os.pwrite(fd, data, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.write(fd, data)


def is_unlinked_or_multi_linked(fd: int) -> bool:
    """检查已打开文件是否被替换/存在多硬链接（Windows 无法可靠判断时返回 False）。"""
    st = os.fstat(fd)
    if IS_WINDOWS:
        return False
    return st.st_nlink != 1


def touch_open_file(fd: int, path: Path) -> None:
    """更新锁文件修改时间戳以通知外部守护进程存在冲突补拉需求。"""
    try:
        if not IS_WINDOWS:
            if os.fstat(fd).st_nlink == 1:
                os.utime(fd)
        else:
            os.utime(path)
    except OSError:
        pass


def is_regular_stat(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode)


def notify_ledger_changed() -> None:
    """向本机桌面前端广播账本更新事件（macOS notify_post / Windows 命名事件）。"""
    if IS_MACOS and _MACOS_NOTIFY is not None:
        try:
            _MACOS_NOTIFY(MACOS_LEDGER_NOTIFY_NAME)
        except OSError:
            pass
    elif IS_WINDOWS:
        handle = _kernel32.OpenEventW(_EVENT_MODIFY_STATE, 0, WINDOWS_LEDGER_EVENT_NAME)
        if handle:
            try:
                _kernel32.SetEvent(handle)
            finally:
                _kernel32.CloseHandle(handle)


def install_termination_handler(callback: Callable[[], None]):
    """安装 SIGTERM 终止回调，返回先前处理器（Windows 亦安全兼容）。"""
    if not hasattr(signal, "SIGTERM"):
        return None
    try:
        return signal.signal(signal.SIGTERM, lambda *_: callback())
    except (ValueError, OSError):
        return None


class PipeReader:
    """Windows 专用非阻塞管道读取桥接器（解决 Windows select 不支持匿名管道的问题）。"""

    def __init__(self, stream):
        self._stream = stream
        self._queue: queue.Queue[bytes | None | BaseException] = queue.Queue()
        self._closed = False
        self._eof = False
        self._thread = threading.Thread(target=self._pump, name="codex-rpc-reader", daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        fd = self._stream.fileno()
        try:
            while not self._closed:
                chunk = os.read(fd, 65536)
                if not chunk:
                    self._queue.put(None)
                    return
                self._queue.put(chunk)
        except OSError as exc:
            if not self._closed:
                self._queue.put(exc)
        except BaseException as exc:
            if not self._closed:
                self._queue.put(exc)

    def read_chunk(self, timeout: float) -> bytes | None:
        """在指定超时内读取下一块字节；返回 b'' 表示超时无数据，None 表示 EOF。"""
        if self._eof:
            return None
        try:
            item = self._queue.get(timeout=max(0.001, timeout))
        except queue.Empty:
            return b""
        if item is None:
            self._eof = True
            return None
        if isinstance(item, BaseException):
            raise item
        return item

    def read_nowait(self) -> tuple[bool, bytes | None]:
        """非阻塞读取队列中已到达的数据；返回 (has_item, chunk_or_none_eof)。"""
        if self._eof:
            return True, None
        try:
            item = self._queue.get_nowait()
        except queue.Empty:
            return False, b""
        if item is None:
            self._eof = True
            return True, None
        if isinstance(item, BaseException):
            raise item
        return True, item

    def close(self) -> None:
        self._closed = True


class _PollingDirectoryWatcher:
    """通用低开销目录轮询监听器（用于 Linux 及 macOS/Windows 无原生监听器时的安全回退）。"""

    def __init__(self, roots: list[Path], index_path: Path, poll_interval: float = 2.0):
        self._roots = roots
        self._index = index_path
        self._interval = poll_interval
        self._seen: dict[Path, tuple[int, int]] = {}
        self._first = True

    def wait_events(self, timeout: float) -> tuple[bool, set[Path]]:
        if self._first:
            self._first = False
            self._seen = self._snapshot()
            return True, set()
        time.sleep(max(0.05, min(self._interval, timeout)))
        current = self._snapshot()
        changed: set[Path] = set()
        for path, sig in current.items():
            if self._seen.get(path) != sig:
                changed.add(path)
        self._seen = current
        return False, changed

    def _snapshot(self) -> dict[Path, tuple[int, int]]:
        result: dict[Path, tuple[int, int]] = {}
        try:
            if not self._index.is_symlink():
                st = self._index.stat()
                result[self._index] = (st.st_mtime_ns, st.st_size)
        except OSError:
            pass
        for root in self._roots:
            if root.is_symlink() or not root.is_dir():
                continue
            for directory, _, filenames in os.walk(root, followlinks=False):
                for name in filenames:
                    if name.startswith("rollout-") and name.endswith((".jsonl", ".jsonl.zst")):
                        target = Path(directory) / name
                        try:
                            if not target.is_symlink():
                                st = target.stat()
                                result[target] = (st.st_mtime_ns, st.st_size)
                        except OSError:
                            continue
        return result

    def close(self) -> None:
        pass


class _MacOSEventsWatcher:
    """macOS 原生 metrics-events（FSEvents + kqueue）子进程监听器封装。"""

    def __init__(self, helper: Path, roots: list[Path], index_path: Path):
        self._roots = roots
        self._index = index_path
        self._child = subprocess.Popen(
            [str(helper), *(str(r) for r in roots), str(index_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            bufsize=0,
        )
        self._sel = selectors.DefaultSelector()
        self._sel.register(self._child.stdout, selectors.EVENT_READ)
        self._buf = b""

    def wait_events(self, timeout: float) -> tuple[bool, set[Path]]:
        ready = self._sel.select(max(0.0, timeout))
        full = False
        paths: set[Path] = set()
        if not ready:
            return full, paths
        data = os.read(self._child.stdout.fileno(), 65536)
        if not data:
            raise RuntimeError("FSEvents helper exited")
        self._buf += data
        frames = self._buf.split(b"\0")
        self._buf = frames.pop()
        for raw in frames:
            if not raw:
                full = True
                continue
            path = Path(os.fsdecode(raw))
            if path == self._index:
                paths.add(path)
            elif any(root in path.parents for root in self._roots) and path.parent.resolve() == path.parent:
                if path.name.startswith("rollout-") and path.name.endswith((".jsonl", ".jsonl.zst")):
                    paths.add(path)
                elif path.is_dir():
                    full = True
        return full, paths

    def close(self) -> None:
        try:
            self._sel.close()
        except OSError:
            pass
        try:
            if self._child.stdin:
                self._child.stdin.close()
        except OSError:
            pass
        try:
            if self._child.stdout:
                self._child.stdout.close()
        except OSError:
            pass
        try:
            self._child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._child.kill()
            self._child.wait()


class _WindowsDirectoryWatcher:
    """Windows 原生 ReadDirectoryChangesW 监听线程（零第三方依赖），目录尚未创建时自动回退轮询。"""

    def __init__(self, home: Path, roots: list[Path], index_path: Path):
        self._home = home
        self._roots = roots
        self._index = index_path
        self._queue: queue.Queue[tuple[bool, Path | None]] = queue.Queue()
        self._stop = threading.Event()
        self._handle = None
        self._fallback = None
        self._thread: threading.Thread | None = None
        self._first = True

        if IS_WINDOWS and home.is_dir():
            handle = _kernel32.CreateFileW(
                str(home),
                _FILE_LIST_DIRECTORY,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_BACKUP_SEMANTICS,
                None,
            )
            if handle and handle != _INVALID_HANDLE_VALUE:
                self._handle = handle
                self._thread = threading.Thread(target=self._run, name="win-fs-watch", daemon=True)
                self._thread.start()
        if self._handle is None:
            self._fallback = _PollingDirectoryWatcher(roots, index_path)

    def _run(self) -> None:
        buf = ctypes.create_string_buffer(65536)
        returned = ctypes.c_uint32(0)
        notify_filter = (
            _FILE_NOTIFY_CHANGE_FILE_NAME
            | _FILE_NOTIFY_CHANGE_DIR_NAME
            | _FILE_NOTIFY_CHANGE_SIZE
            | _FILE_NOTIFY_CHANGE_LAST_WRITE
        )
        while not self._stop.is_set() and self._handle is not None:
            ok = _kernel32.ReadDirectoryChangesW(
                self._handle,
                buf,
                len(buf),
                1,  # bWatchSubtree = True
                notify_filter,
                ctypes.byref(returned),
                None,
                None,
            )
            if not ok or self._stop.is_set():
                break
            nbytes = returned.value
            if nbytes == 0:
                self._queue.put((True, None))
                continue
            offset = 0
            raw = buf.raw[:nbytes]
            while offset + 12 <= nbytes:
                next_off = int.from_bytes(raw[offset:offset + 4], "little")
                name_len = int.from_bytes(raw[offset + 8:offset + 12], "little")
                name_end = offset + 12 + name_len
                if name_end <= nbytes:
                    rel = raw[offset + 12:name_end].decode("utf-16-le", errors="ignore")
                    target = self._home / rel
                    if target == self._index:
                        self._queue.put((False, target))
                    elif target.name.startswith("rollout-") and target.name.endswith((".jsonl", ".jsonl.zst")):
                        self._queue.put((False, target))
                if next_off == 0:
                    break
                offset += next_off

    def wait_events(self, timeout: float) -> tuple[bool, set[Path]]:
        if self._fallback is not None:
            return self._fallback.wait_events(timeout)
        if self._first:
            self._first = False
            return True, set()
        full = False
        paths: set[Path] = set()
        try:
            is_full, item = self._queue.get(timeout=max(0.05, timeout))
            if is_full:
                full = True
            elif item is not None:
                paths.add(item)
        except queue.Empty:
            return False, set()
        # 合并短时间内连续到达的同一批文件系统事件，减少重复扫描
        while True:
            try:
                is_full, item = self._queue.get_nowait()
                if is_full:
                    full = True
                elif item is not None:
                    paths.add(item)
            except queue.Empty:
                break
        return full, paths

    def close(self) -> None:
        self._stop.set()
        if self._handle is not None and IS_WINDOWS:
            try:
                _kernel32.CancelIoEx(self._handle, None)
            except OSError:
                pass
            try:
                _kernel32.CloseHandle(self._handle)
            except OSError:
                pass
            self._handle = None
        if self._fallback is not None:
            self._fallback.close()


def create_fs_watcher(home: Path, roots: list[Path], index_path: Path, helper_path: Path | None = None):
    """按当前平台创建最合适的目录事件监听器。"""
    if IS_MACOS and helper_path is not None and helper_path.is_file() and os.access(helper_path, os.X_OK):
        return _MacOSEventsWatcher(helper_path, roots, index_path)
    if IS_WINDOWS:
        return _WindowsDirectoryWatcher(home, roots, index_path)
    return _PollingDirectoryWatcher(roots, index_path)
