#!/usr/bin/env bash
# macOS 一键编译并安装 Codex Metrics（后台守护进程 + 原生菜单栏应用 + CLI）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CODEX_HOME_DIR="${CODEX_HOME:-$HOME/.codex}"
METRICS_DIR="$CODEX_HOME_DIR/token-metrics"
APP_DIR="$HOME/Applications"
APP_PATH="$APP_DIR/CodexMetrics.app"
LAUNCH_AGENT_DIR="$HOME/Library/LaunchAgents"
LAUNCH_PLIST="$LAUNCH_AGENT_DIR/local.codex-token-metrics.plist"
CLI_LINK="$HOME/.local/bin/codex-metrics"

ARCH="$(uname -m)"
if [[ "$ARCH" != "arm64" && "$ARCH" != "x86_64" ]]; then
  echo "❌ 不支持的 macOS 架构：$ARCH" >&2
  exit 1
fi

for tool in clang swiftc swift iconutil codesign; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "❌ 未检测到 $tool，请先运行 xcode-select --install 安装 Xcode Command Line Tools。" >&2
    exit 1
  fi
done

PYTHON_BIN=""
for candidate in \
  "${CODEX_METRICS_PYTHON:-}" \
  "$(command -v python3 2>/dev/null || true)" \
  "/opt/homebrew/bin/python3" \
  "/usr/local/bin/python3" \
  "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3" \
  "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3" \
  "/Library/Frameworks/Python.framework/Versions/3.11/bin/python3"; do
  if [[ -n "$candidate" && -x "$candidate" ]]; then
    if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      PYTHON_BIN="$candidate"
      break
    fi
  fi
done

if [[ -z "$PYTHON_BIN" ]]; then
  echo "❌ 未检测到 Python 3.11+（请通过 Homebrew 安装 brew install python@3.12 或设置 CODEX_METRICS_PYTHON）" >&2
  exit 1
fi
echo "使用 Python：$PYTHON_BIN ($("$PYTHON_BIN" --version 2>&1))"

STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/codex-metrics-install.XXXXXX")"
trap 'rm -rf "$STAGE_DIR"' EXIT

echo "1/5 准备核心脚本至 $METRICS_DIR ..."
mkdir -p "$METRICS_DIR" "$APP_DIR" "$LAUNCH_AGENT_DIR" "$HOME/.local/bin"
chmod 700 "$METRICS_DIR"

for f in codex-metrics platform_compat.py live_quota.py enrichment.py metrics_daemon.py zstd_rollout.py rates.json metrics-events.c; do
  cp "$ROOT_DIR/core/$f" "$METRICS_DIR/$f"
done
# 写入当前机器实际 python3 路径，确保 LaunchAgent 在最小 PATH 下仍可稳定执行
"$PYTHON_BIN" - "$METRICS_DIR/codex-metrics" "$PYTHON_BIN" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
py = sys.argv[2]
lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
if lines and lines[0].startswith("#!"):
    lines[0] = f"#!{py} -I\n"
p.write_text("".join(lines), encoding="utf-8")
PY
chmod 700 "$METRICS_DIR/codex-metrics"
chmod 600 "$METRICS_DIR/"*.py "$METRICS_DIR/rates.json" "$METRICS_DIR/metrics-events.c"

echo "2/5 编译原生文件事件监听器 metrics-events ($ARCH) ..."
clang -O2 -Wall -Wextra -arch "$ARCH" \
  -framework CoreServices -framework CoreFoundation \
  "$ROOT_DIR/core/metrics-events.c" \
  -o "$STAGE_DIR/metrics-events"
chmod 700 "$STAGE_DIR/metrics-events"
mv "$STAGE_DIR/metrics-events" "$METRICS_DIR/metrics-events"

echo "3/5 编译并打包原生 SwiftUI 菜单栏应用 CodexMetrics.app ($ARCH) ..."
STAGE_APP="$STAGE_DIR/CodexMetrics.app"
mkdir -p "$STAGE_APP/Contents/MacOS" "$STAGE_APP/Contents/Resources/Source"

swiftc -O -parse-as-library \
  -target "${ARCH}-apple-macos14.0" \
  -import-objc-header "$ROOT_DIR/apps/macos/MetricsBridge.h" \
  "$ROOT_DIR/apps/macos/App.swift" \
  "$ROOT_DIR/apps/macos/Data.swift" \
  "$ROOT_DIR/apps/macos/Platform.swift" \
  "$ROOT_DIR/apps/macos/Views.swift" \
  -lsqlite3 \
  -framework AppKit -framework SwiftUI -framework ServiceManagement -framework UniformTypeIdentifiers \
  -o "$STAGE_APP/Contents/MacOS/CodexMetrics"

cp "$ROOT_DIR/apps/macos/Info.plist" "$STAGE_APP/Contents/Info.plist"
cp "$ROOT_DIR/apps/macos/"*.swift "$ROOT_DIR/apps/macos/MetricsBridge.h" "$STAGE_APP/Contents/Resources/Source/"

# 动态生成 AppIcon.icns（仓库无需保存二进制图标）
ICONSET_DIR="$STAGE_DIR/AppIcon.iconset"
swift "$ROOT_DIR/apps/macos/IconMaker.swift" "$ICONSET_DIR"
iconutil -c icns "$ICONSET_DIR" -o "$STAGE_APP/Contents/Resources/AppIcon.icns"

codesign --force --sign - --identifier local.codexmetrics.desktop "$STAGE_APP"
codesign --verify --strict "$STAGE_APP"

pkill -x CodexMetrics 2>/dev/null || true
sleep 0.2
rm -rf "$APP_PATH"
mv "$STAGE_APP" "$APP_PATH"

echo "4/5 注册后台采集守护进程 LaunchAgent 与 CLI 软链 ..."
ln -sfn "$METRICS_DIR/codex-metrics" "$CLI_LINK"

cat > "$LAUNCH_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>EnvironmentVariables</key>
	<dict>
		<key>PATH</key>
		<string>/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
	</dict>
	<key>KeepAlive</key>
	<true/>
	<key>Label</key>
	<string>local.codex-token-metrics</string>
	<key>ProgramArguments</key>
	<array>
		<string>${METRICS_DIR}/codex-metrics</string>
		<string>daemon</string>
	</array>
	<key>RunAtLoad</key>
	<true/>
	<key>ThrottleInterval</key>
	<integer>10</integer>
</dict>
</plist>
PLIST
chmod 600 "$LAUNCH_PLIST"

DOMAIN="gui/$(id -u)"
launchctl bootout "$DOMAIN/local.codex-token-metrics" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$LAUNCH_PLIST"
launchctl kickstart -k "$DOMAIN/local.codex-token-metrics"

echo "5/5 启动菜单栏应用 ..."
open -g -a "$APP_PATH"

echo ""
echo "✅ macOS 安装完成！"
echo "   - 菜单栏应用：$APP_PATH"
echo "   - 后台守护进程：local.codex-token-metrics"
echo "   - 命令行入口：$CLI_LINK（如未在 PATH 中，请将 ~/.local/bin 加入 PATH）"
