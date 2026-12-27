#!/usr/bin/env bash
# macOS 一键卸载 Codex Metrics（默认保留 ~/.codex/token-metrics/metrics.sqlite3 历史账本，传 --purge 一并删除）
set -euo pipefail

PURGE=false
if [[ "${1:-}" == "--purge" ]]; then
  PURGE=true
fi

CODEX_HOME_DIR="${CODEX_HOME:-$HOME/.codex}"
METRICS_DIR="$CODEX_HOME_DIR/token-metrics"
APP_PATH="$HOME/Applications/CodexMetrics.app"
LAUNCH_PLIST="$HOME/Library/LaunchAgents/local.codex-token-metrics.plist"
CLI_LINK="$HOME/.local/bin/codex-metrics"

echo "1/3 停止守护进程与菜单栏应用 ..."
DOMAIN="gui/$(id -u)"
launchctl bootout "$DOMAIN/local.codex-token-metrics" 2>/dev/null || true
pkill -x CodexMetrics 2>/dev/null || true

echo "2/3 移除应用包、LaunchAgent 与 CLI 软链 ..."
rm -rf "$APP_PATH" "$LAUNCH_PLIST" "$CLI_LINK"

if [[ "$PURGE" == "true" ]]; then
  echo "3/3 清理全部本地数据与账本：$METRICS_DIR ..."
  rm -rf "$METRICS_DIR"
else
  echo "3/3 移除程序脚本（保留历史账本 $METRICS_DIR/metrics.sqlite3*）..."
  rm -f "$METRICS_DIR/codex-metrics" "$METRICS_DIR/"*.py "$METRICS_DIR/metrics-events" "$METRICS_DIR/metrics-events.c" "$METRICS_DIR/rates.json"
fi

echo "✅ macOS 卸载完成。"
