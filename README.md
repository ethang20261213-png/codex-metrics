# Codex Metrics

面向 OpenAI Codex 用户的**纯本地、零遥测、跨平台（macOS + Windows）**实时额度监控与 Token 用量统计工具。

通过本机官方 `codex app-server --stdio` 协议同步实时账号额度，并增量解析本地 `~/.codex/sessions/` 会话日志写入 SQLite 账本，提供原生 macOS 菜单栏应用、原生 Windows 系统托盘应用与跨平台命令行看板。

> **免责声明**：本项目为独立的开源社区工具，与 OpenAI 无官方关联。

---

## 核心特性

- **实时额度与周期裁决**：
  - 通过官方本机 `codex app-server --stdio` 实时同步 7 天 / 5 小时及附加额度桶；
  - 活跃期采用短保活复用会话（空闲 120 秒自动回收至零常驻内存），单次刷新耗时约 `0.6–1s`；
  - 内置自适应同周期 `resets_at` 漂移容差、Keep-Alive 断连透明重建、`429` 温和退避与合盖休眠唤醒快速自愈。
- **极致低耗后台与前端**：
  - 弹窗关闭时零高频轮询，macOS 通过 Darwin `notify_post` + 轻量胶囊读（实测 `< 0.5ms`，稳态 CPU `~0.0%`）；Windows 通过 Win32 命名事件 `Local\CodexMetricsLedgerChangedV3` 唤醒更新托盘百分比徽章；
  - 内置 `daily_speed_usage` 物化日速表与局部索引，历史账本查询毫秒级响应。
- **全维度本地统计**：
  - 加权输出速率（`tok/s`）与最近一步速率、本次任务 / 今日 / 近 7 天 / 累计 Token、缓存命中率、近 7 天每日趋势与最近任务明细；
  - 支持 `.jsonl` 与 `.jsonl.zst`（自动按 `zstd` / `zstandard` / `node` 探测流式解压）。
- **隐私与安全边界**：
  - 100% 本地运行，零遥测、零统计上报、不直连任何第三方接口；
  - 绝不持久化或对外展示原始接口正文、账号邮箱、Token 或密钥，所有错误出口严格脱敏为固定中文分类；
  - 不记录对话正文内容，仅提取脱敏后的用量数字、阶段枚举与短任务标题（并自动过滤含疑似凭据的文本）。

---

## 平台支持矩阵

| 平台 | 当前状态 | 后台采集与实时额度 | 桌面原生前端 | 文件变动监听 |
| :--- | :--- | :--- | :--- | :--- |
| **macOS**（Apple Silicon / Intel，macOS 14+） | **正式发布（v1.0.0）** | 完整支持（`LaunchAgent`） | 原生 SwiftUI 菜单栏胶囊与玻璃拟态弹窗 | 原生 C `FSEvents + kqueue`（`metrics-events`） |
| **Windows**（Windows 10/11 x64） | **Beta 预览**（CI 已编通，待实机 UI 调优） | 完整支持（无黑框后台常驻） | 原生 .NET 8 WPF 系统托盘徽章与圆角悬浮窗 | 原生 Win32 `ReadDirectoryChangesW`（零第三方依赖） |
| **Linux / WSL** | **CLI 支持** | 完整支持（CLI 与守护进程） | 命令行看板（`watch` / `today` / `quota`） | 轻量增量扫描 |

---

## 仓库结构

```text
codex-metrics/
├── core/                       # 跨平台 Python 采集与实时额度引擎（零第三方 Python 依赖）
│   ├── codex-metrics           # 统一 CLI 入口
│   ├── platform_compat.py      # macOS / Windows / Linux 平台适配层
│   ├── live_quota.py           # 实时额度同步、保活会话与休眠唤醒恢复
│   ├── enrichment.py           # 附加索引、活动脉搏与物化日速表
│   ├── metrics_daemon.py       # 跨平台常驻守护进程
│   ├── zstd_rollout.py         # .jsonl.zst 跨平台自动探测流式解压
│   ├── metrics-events.c        # macOS 原生 FSEvents/kqueue 监听器
│   └── rates.json              # API 等效费率参考表（可按需自定义）
├── apps/
│   ├── macos/                  # macOS 原生 SwiftUI 菜单栏应用源码
│   └── windows/                # Windows .NET 8 WPF 系统托盘应用源码
├── scripts/
│   ├── install-macos.sh        # macOS 一键编译与安装脚本
│   ├── uninstall-macos.sh      # macOS 一键卸载脚本
│   ├── install-windows.ps1     # Windows 一键编译/部署脚本
│   └── uninstall-windows.ps1   # Windows 一键卸载脚本
├── tests/                      # 跨平台回归测试（macOS & Windows 双平台 CI 验证）
└── .github/workflows/ci.yml    # GitHub Actions 双平台自动构建与测试
```

---

## 快速安装

### macOS（正式发布）

前置要求：macOS 14.0+（Sonoma / Sequoia）、Xcode Command Line Tools（`clang` / `swiftc`）、Python 3.11+、本机已安装官方 ChatGPT / Codex CLI。

```bash
git clone https://github.com/ethang20261213-png/codex-metrics.git
cd codex-metrics
chmod +x scripts/install-macos.sh scripts/uninstall-macos.sh
./scripts/install-macos.sh
```

脚本会自动完成：
1. 复制核心引擎至 `~/.codex/token-metrics/`；
2. 按本机架构（`arm64` / `x86_64`）编译 `metrics-events` 与 `~/Applications/CodexMetrics.app` 并执行本地代码签名；
3. 注册 `LaunchAgent` 后台守护进程与 `~/.local/bin/codex-metrics` 命令行软链；
4. 启动顶部菜单栏图标（如需开机启动菜单栏应用，可在应用菜单中开启）。

**卸载 macOS 版**（默认保留历史账本 `metrics.sqlite3`，加 `--purge` 一并删除）：
```bash
./scripts/uninstall-macos.sh
# 如需彻底删除历史数据库：
./scripts/uninstall-macos.sh --purge
```

### Windows（Beta 预览）

> Windows 版目前为预览阶段：跨平台采集引擎与 `.NET 8 WPF` 托盘端已通过 GitHub Actions `windows-latest` 全量编译与单测，欢迎实机体验并提交 Issue 反馈视觉或交互细节。

前置要求：Windows 10/11 (x64)、Python 3.11+、[.NET 8 Desktop Runtime](https://dotnet.microsoft.com/download/dotnet/8.0)（若从源码本地编译需安装 .NET 8 SDK）、本机已安装官方 `codex` CLI。

在 PowerShell 中运行：

```powershell
git clone https://github.com/ethang20261213-png/codex-metrics.git
cd codex-metrics
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
```

如果不想安装 .NET 8 SDK，也可以从 GitHub Actions / Releases 下载预编译好的 `CodexMetrics.exe`，通过 `-PrebuiltExe` 直接部署：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1 -PrebuiltExe .\CodexMetrics.exe
```

**卸载 Windows 版**（默认保留历史账本，加 `-Purge` 彻底清理）：
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall-windows.ps1
```

---

## 常用命令行（macOS / Windows / Linux 通用）

```bash
codex-metrics today                 # 按本地时区查看今日汇总
codex-metrics days                  # 列出每日用量明细
codex-metrics turns --limit 10      # 查看最近 10 轮速率与首字耗时
codex-metrics sessions --limit 5    # 查看最近 5 个会话汇总
codex-metrics quota --print         # 查看最新实时额度
codex-metrics quota --force --print # 强制立即拉取最新额度
codex-metrics watch                 # 命令行实时刷新看板
codex-metrics export --level turns > turns.csv  # 导出 CSV
```

> 可通过环境变量 `CODEX_HOME` 指定自定义 Codex 目录，通过 `CODEX_METRICS_TZ` 指定统计日期切分时区（默认跟随系统本地时区）。

---

## 本地运行测试

```bash
# macOS 可选先编译 metrics-events 以启用原生 FSEvents 句柄裁剪测试
clang -O2 -Wall -Wextra -arch "$(uname -m)" -framework CoreServices -framework CoreFoundation core/metrics-events.c -o core/metrics-events

python3 -W error::ResourceWarning -m unittest discover -s tests -p "test_*.py" -v
```

---

## 开源协议

基于 [MIT License](LICENSE) 开源。
