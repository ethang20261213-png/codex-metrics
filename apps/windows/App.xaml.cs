using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using Microsoft.Win32;
using Forms = System.Windows.Forms;

namespace CodexMetrics.Windows
{
    /// <summary>
    /// Windows 系统托盘宿主：
    /// - 弹窗关闭时零高频轮询，通过 Win32 命名事件 Local\CodexMetricsLedgerChangedV3 与 60s 兜底更新托盘徽章；
    /// - 单击托盘图标弹出精致圆角看板并触发一次增量实时额度同步。
    /// </summary>
    public partial class App : Application
    {
        private const string SingletonMutexName = "Local\\CodexMetricsWindowsSingletonV1";
        private const string LedgerEventName = "Local\\CodexMetricsLedgerChangedV3";
        private const string RunRegistryPath = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private const string RunValueName = "CodexMetrics";

        private Mutex? _singletonMutex;
        private Forms.NotifyIcon? _trayIcon;
        private Forms.ToolStripMenuItem? _autostartItem;
        private MainWindow? _popup;
        private EventWaitHandle? _ledgerEvent;
        private CancellationTokenSource? _cts;
        private readonly MetricsReader _reader = new();
        private string _lastTrayKey = "";
        private Icon? _currentIcon;

        protected override void OnStartup(StartupEventArgs e)
        {
            base.OnStartup(e);

            bool createdNew;
            _singletonMutex = new Mutex(true, SingletonMutexName, out createdNew);
            if (!createdNew)
            {
                Shutdown(0);
                return;
            }

            // 托盘启动时确保后台采集守护进程在线（daemon.lock 保证全局单实例）
            MetricsReader.EnsureDaemonStarted();

            _popup = new MainWindow(_reader, TriggerForceQuotaRefreshAsync);
            BuildTrayIcon();
            RefreshTrayOnly();
            StartLedgerEventListener();
        }

        private void BuildTrayIcon()
        {
            var menu = new Forms.ContextMenuStrip();

            var openItem = new Forms.ToolStripMenuItem("显示用量面板");
            openItem.Click += (_, _) => Dispatcher.Invoke(TogglePopup);
            menu.Items.Add(openItem);

            var refreshItem = new Forms.ToolStripMenuItem("立即刷新实时额度");
            refreshItem.Click += (_, _) => _ = TriggerForceQuotaRefreshAsync();
            menu.Items.Add(refreshItem);

            menu.Items.Add(new Forms.ToolStripSeparator());

            _autostartItem = new Forms.ToolStripMenuItem("开机自动启动")
            {
                CheckOnClick = true,
                Checked = IsAutoStartEnabled(),
            };
            _autostartItem.Click += (_, _) =>
            {
                if (_autostartItem is not null)
                {
                    SetAutoStartEnabled(_autostartItem.Checked);
                    _autostartItem.Checked = IsAutoStartEnabled();
                }
            };
            menu.Items.Add(_autostartItem);

            var openDirItem = new Forms.ToolStripMenuItem("打开数据目录");
            openDirItem.Click += (_, _) => OpenMetricsDirectory();
            menu.Items.Add(openDirItem);

            menu.Items.Add(new Forms.ToolStripSeparator());

            var exitItem = new Forms.ToolStripMenuItem("退出 Codex 用量");
            exitItem.Click += (_, _) => Dispatcher.Invoke(() => Shutdown(0));
            menu.Items.Add(exitItem);

            _currentIcon = TrayIconRenderer.RenderBadge("--", active: false, warning: false);
            _trayIcon = new Forms.NotifyIcon
            {
                Icon = _currentIcon,
                Text = "Codex 用量 · 正在读取",
                Visible = true,
                ContextMenuStrip = menu,
            };
            _trayIcon.MouseClick += (_, args) =>
            {
                if (args.Button == Forms.MouseButtons.Left)
                {
                    Dispatcher.Invoke(TogglePopup);
                }
            };
        }

        private void TogglePopup()
        {
            if (_popup is null) return;
            if (_popup.IsVisible)
            {
                _popup.Hide();
                return;
            }
            _popup.ShowNearTray();
            _ = TriggerLightQuotaRefreshAsync();
        }

        private void StartLedgerEventListener()
        {
            _cts = new CancellationTokenSource();
            var token = _cts.Token;
            try
            {
                _ledgerEvent = new EventWaitHandle(false, EventResetMode.AutoReset, LedgerEventName);
            }
            catch
            {
                _ledgerEvent = null;
            }

            Task.Run(() =>
            {
                var handles = _ledgerEvent is not null
                    ? new WaitHandle[] { _ledgerEvent, token.WaitHandle }
                    : new WaitHandle[] { token.WaitHandle };

                while (!token.IsCancellationRequested)
                {
                    // 弹窗隐藏时 60s 兜底；收到 Python 守护进程 SetEvent 立即响应（约 0% 后台 CPU）
                    int signaled = WaitHandle.WaitAny(handles, TimeSpan.FromSeconds(60));
                    if (token.IsCancellationRequested) break;
                    if (_ledgerEvent is not null && signaled == 0)
                    {
                        // 合并短时间内多次写入信号
                        Thread.Sleep(250);
                    }
                    Dispatcher.BeginInvoke(() =>
                    {
                        RefreshTrayOnly();
                        if (_popup is not null && _popup.IsVisible)
                        {
                            _popup.ReloadFromDisk();
                        }
                    });
                }
            }, token);
        }

        private void RefreshTrayOnly()
        {
            if (_trayIcon is null) return;
            try
            {
                var capsule = _reader.LoadCapsule();
                var (badge, warn, active, tip) = capsule.BuildDisplay(dbFailed: false);
                ApplyTrayVisual(badge, active, warn, tip);
            }
            catch
            {
                ApplyTrayVisual("!", active: false, warning: true, "Codex 用量 · 本地数据暂不可用");
            }
        }

        private void ApplyTrayVisual(string badge, bool active, bool warning, string tooltip)
        {
            if (_trayIcon is null) return;
            var key = $"{badge}|{active}|{warning}";
            if (key != _lastTrayKey)
            {
                var nextIcon = TrayIconRenderer.RenderBadge(badge, active, warning);
                var prev = _currentIcon;
                _currentIcon = nextIcon;
                _trayIcon.Icon = nextIcon;
                prev?.Dispose();
                _lastTrayKey = key;
            }
            // NotifyIcon.Text 最长支持 127 字符，安全截断避免抛 ArgumentOutOfRangeException
            _trayIcon.Text = tooltip.Length > 120 ? tooltip[..120] : tooltip;
        }

        private async Task TriggerLightQuotaRefreshAsync()
        {
            await MetricsReader.RunCliAsync("quota", "--min-age", "8").ConfigureAwait(false);
            await Dispatcher.InvokeAsync(() =>
            {
                RefreshTrayOnly();
                _popup?.ReloadFromDisk();
            });
        }

        private async Task TriggerForceQuotaRefreshAsync()
        {
            await MetricsReader.RunCliAsync("quota", "--force").ConfigureAwait(false);
            await Dispatcher.InvokeAsync(() =>
            {
                RefreshTrayOnly();
                _popup?.ReloadFromDisk();
            });
        }

        private static bool IsAutoStartEnabled()
        {
            try
            {
                using var key = Registry.CurrentUser.OpenSubKey(RunRegistryPath, writable: false);
                var val = key?.GetValue(RunValueName) as string;
                return !string.IsNullOrWhiteSpace(val);
            }
            catch
            {
                return false;
            }
        }

        private static void SetAutoStartEnabled(bool enable)
        {
            try
            {
                using var key = Registry.CurrentUser.OpenSubKey(RunRegistryPath, writable: true);
                if (key is null) return;
                if (enable)
                {
                    var exePath = Environment.ProcessPath;
                    if (!string.IsNullOrWhiteSpace(exePath))
                    {
                        key.SetValue(RunValueName, $"\"{exePath}\"");
                    }
                }
                else
                {
                    key.DeleteValue(RunValueName, throwOnMissingValue: false);
                }
            }
            catch
            {
                // 静默忽略权限异常
            }
        }

        private static void OpenMetricsDirectory()
        {
            var dir = MetricsReader.ResolveMetricsDir();
            Directory.CreateDirectory(dir);
            try
            {
                Process.Start(new ProcessStartInfo("explorer.exe", dir) { UseShellExecute = true });
            }
            catch
            {
                // 静默忽略
            }
        }

        protected override void OnExit(ExitEventArgs e)
        {
            _cts?.Cancel();
            _ledgerEvent?.Dispose();
            if (_trayIcon is not null)
            {
                _trayIcon.Visible = false;
                _trayIcon.Dispose();
            }
            _currentIcon?.Dispose();
            _singletonMutex?.Dispose();
            base.OnExit(e);
        }
    }
}
