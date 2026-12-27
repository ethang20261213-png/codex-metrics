"""跨平台流式解压 Codex .jsonl.zst 会话日志（自动探测 zstd / zstandard / node，无硬编码路径）。"""
from __future__ import annotations

import os
import shutil
from contextlib import contextmanager
from pathlib import Path
from subprocess import DEVNULL, PIPE, Popen

from platform_compat import IS_WINDOWS, build_command_argv, hidden_popen_kwargs


def _find_posix_tool(name: str) -> str | None:
    """优先走 PATH，未命中时补查 macOS/Linux 常见安装目录（兼容 LaunchAgent 极简 PATH）。"""
    found = shutil.which(name)
    if found:
        return found
    for directory in (Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path.home() / ".local" / "bin"):
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None

DECOMPRESS_JS = """
const { pipeline } = require('node:stream/promises');
const { createZstdDecompress } = require('node:zlib');
const decoder = createZstdDecompress();
let inputBytes = 0;
process.stdin.on('data', chunk => { inputBytes += chunk.length; });
pipeline(process.stdin, decoder, process.stdout).then(
  () => { if (decoder.bytesWritten !== inputBytes) process.exitCode = 1; },
  () => { process.exitCode = 1; }
);
"""


def detect_zstd_backend() -> tuple[str, str | None]:
    """按系统 zstd CLI -> Python zstandard -> Node.js (v22.15+ 内置 zstd) 顺序探测可用解压器。"""
    env_zstd = os.environ.get("CODEX_METRICS_ZSTD", "").strip()
    if env_zstd and os.path.isfile(env_zstd):
        return "zstd_cli", env_zstd

    for name in (("zstd.exe", "zstd") if IS_WINDOWS else ("zstd",)):
        found = shutil.which(name) if IS_WINDOWS else _find_posix_tool(name)
        if found:
            return "zstd_cli", found

    try:
        import zstandard  # noqa: F401
        return "zstandard", None
    except ImportError:
        pass

    env_node = os.environ.get("CODEX_METRICS_NODE", "").strip()
    if env_node and os.path.isfile(env_node):
        return "node", env_node

    for name in (("node.exe", "node") if IS_WINDOWS else ("node",)):
        found = shutil.which(name) if IS_WINDOWS else _find_posix_tool(name)
        if found:
            return "node", found

    return "none", None


@contextmanager
def open_zstd(fd: int):
    """基于已打开文件描述符返回二进制可读流；调用方保留 fd 所有权。"""
    backend, binary = detect_zstd_backend()

    if backend == "zstandard":
        import zstandard

        dup_fd = os.dup(fd)
        raw = os.fdopen(dup_fd, "rb", closefd=True)
        try:
            dctx = zstandard.ZstdDecompressor()
            with dctx.stream_reader(raw, closefd=False) as reader:
                yield reader
        finally:
            raw.close()
        return

    if backend == "zstd_cli" and binary:
        argv = build_command_argv(binary, ["-d", "-q", "-c"])
        with Popen(
            argv, stdin=fd, stdout=PIPE, stderr=DEVNULL, **hidden_popen_kwargs()
        ) as process:
            try:
                assert process.stdout is not None
                yield process.stdout
                while process.stdout.read(64 * 1024):
                    pass
            except BaseException:
                process.kill()
                raise
            if process.wait():
                raise OSError("无法解压 Zstandard 会话日志")
        return

    if backend == "node" and binary:
        argv = build_command_argv(binary, ["--eval", DECOMPRESS_JS])
        env = {"SYSTEMROOT": os.environ["SYSTEMROOT"]} if IS_WINDOWS and "SYSTEMROOT" in os.environ else {}
        with Popen(
            argv, stdin=fd, stdout=PIPE, stderr=DEVNULL, env=env, **hidden_popen_kwargs()
        ) as process:
            try:
                assert process.stdout is not None
                yield process.stdout
                while process.stdout.read(64 * 1024):
                    pass
            except BaseException:
                process.kill()
                raise
            if process.wait():
                raise OSError("无法解压 Zstandard 会话日志")
        return

    raise OSError("未检测到可用的 Zstandard 解压工具（请安装 zstd、Python zstandard 或 Node.js 22.15+）")
